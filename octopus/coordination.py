"""Coordination records share the mailbox transaction and survive a host reload."""
import json
import os
import re
import secrets
import time


BLOCKING = ("question", "escalation", "verification", "material", "submission")


def fail(code):
    return {"ok": False, "code": code, "error": code.replace("_", " ")}


def audit(db, team, event, **info):
    db.execute("INSERT INTO audit_log(ts,event,team_id,details_json) VALUES(?,?,?,?)",
               (time.time(), event, team, json.dumps(info)))


def dependencies(db, team, member=None):
    rows = db.execute("""
        SELECT m.msg_id, m.sender_alias AS sender, m.sender_id, m.kind, m.delivery_state,
               m.answered_by_msg_id AS reply, COALESCE(d.assignee,m.recipient_id) AS assignee,
               r.alias AS responsible, r.status AS availability, r.role_kind,
               COALESCE(d.reason,'') AS reason,
               CASE WHEN d.decision IN ('accepted','waived','superseded') THEN d.decision
                    WHEN d.decision='transfer' THEN 'transferred'
                    WHEN m.answered_by_msg_id IS NOT NULL THEN 'answered'
                    ELSE 'open' END AS state
          FROM messages m LEFT JOIN decisions d ON d.msg_id=m.msg_id
          LEFT JOIN members r ON r.member_id=COALESCE(d.assignee,m.recipient_id)
         WHERE m.team_id=? AND m.kind IN (?,?,?,?,?) ORDER BY m.created_at,m.msg_id
    """, (team, *BLOCKING))
    return [dict(row) for row in rows if not member or member in (row['sender_id'], row['assignee'])]


def pending(items):
    return [i['msg_id'] for i in items if i['state'] in ('open', 'answered', 'transferred')]


def decide(db, team, args):
    mid, choice = args.get('msg_id'), args.get('decision')
    reason = args.get('reason')
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 512:
        return fail('reason_required')
    if mid not in pending(dependencies(db, team)):
        return fail('unknown_or_settled_dependency')
    assignee = None
    if choice == 'transfer':
        target = db.execute("""SELECT member_id FROM members WHERE team_id=? AND (alias=? OR member_id=?)
                            AND status IN ('running','finished')""", (team, args.get('member'), args.get('member'))).fetchall()
        if len(target) != 1:
            return fail('target_unavailable')
        assignee = target[0][0]
    elif choice not in ('accepted', 'superseded', 'waived'):
        return fail('invalid_decision')
    db.execute("""INSERT INTO decisions(msg_id,decision,reason,assignee) VALUES(?,?,?,?)
                  ON CONFLICT(msg_id) DO UPDATE SET decision=excluded.decision,reason=excluded.reason,
                  assignee=COALESCE(excluded.assignee,decisions.assignee)""", (mid, choice, reason, assignee))
    audit(db, team, 'dependency_decision', msg_id=mid, decision=choice, reason=reason, assignee=assignee)
    return {'ok': True, 'msg_id': mid, 'decision': choice, 'assignee': assignee}


def control(store, session, child, args, key):
    if child or not session:
        return fail('not_authorized')
    with store.write_tx() as db:
        owner = db.execute("SELECT * FROM teams WHERE owner_session_id=? AND status!='closed'", (session,)).fetchone()
        if not owner or args.get('team_id') not in (None, owner['team_id']):
            return fail('not_authorized')
        team = owner['team_id']
        action = args['action']
        if owner['status'] != 'open' and action not in ('inspect', 'resume_wave'):
            return fail('team_suspended')
        if state(db, team).get('dormant') and action not in ('inspect', 'resume_wave'):
            return fail('resume_wave_first')
        if action in ('end_wave', 'resume_wave'):
            if owner['activation_mode'] != 'persistent':
                return fail('persistent_selection_required')
            if not key or owner['owner_session_key'] != key:
                return fail('session_key_mismatch')
            pause = action == 'end_wave'
            if not pause and args.get('objective') != owner['objective']:
                return fail('objective_mismatch')
            if pause and pending(dependencies(db, team)):
                return fail('unresolved_questions')
            if db.execute("""SELECT 1 FROM members WHERE team_id=? AND
                             (status IN ('running','starting','reserved') OR pending_continue_authorized=1)""", (team,)).fetchone():
                return fail('workers_active')
            if owner['status'] == 'suspended':
                if owner['suspension_reason'] == 'compaction_parent_collision':
                    return fail('ambiguous_identity')
                db.execute("UPDATE teams SET status='open',suspension_reason='',owner_pid=? WHERE team_id=?",
                           (os.getpid(), team))
                # Suspended members and writer leases must never resume by implication.
            elif owner['owner_pid'] != os.getpid():
                return fail('session_revalidation_required')
            elif not pause and not state(db, team).get('dormant'):
                return fail('wave_already_active')
            db.execute("""INSERT INTO coordination(team_id,dormant) VALUES(?,?) ON CONFLICT(team_id)
                          DO UPDATE SET dormant=excluded.dormant,notice='',wake_state='',recovery=''""", (team, int(pause)))
            audit(db, team, action)
            return {'ok': True, 'mode_state': 'dormant' if pause else 'active'}
        if action == 'ack_event':
            current = state(db, team)
            if not current.get('notice') or current['notice'] != args.get('notice'):
                return fail('stale_notice')
            seen = set(json.loads(current['seen'])) | set(signals(db, team))
            db.execute("UPDATE coordination SET seen=?,notice='',wake_state='acknowledged' WHERE team_id=?",
                       (json.dumps(sorted(seen)), team))
            audit(db, team, 'notice_ack', notice=current['notice'])
            return {'ok': True, 'outstanding': pending(dependencies(db, team))}
        if action == 'recover_writer':
            reason = args.get('reason')
            if not isinstance(reason, str) or not reason.strip() or len(reason) > 512:
                return fail('reason_required')
            if not owner['campaign_id'] or owner['secretary_member_id'] or not available(db, owner):
                return fail('revoke_secretary_first')
            db.execute("""INSERT INTO coordination(team_id,recovery) VALUES(?,?)
                          ON CONFLICT(team_id) DO UPDATE SET recovery=excluded.recovery,bound_parent='',writer_fault=''""", (team, reason))
            audit(db, team, 'parent_recovery', reason=reason)
            return {'ok': True, 'recovery': reason}
        if action == 'resolve':
            return decide(db, team, args)
        if action == 'inspect':
            row = db.execute('SELECT msg_id,body,evidence_json FROM messages WHERE team_id=? AND msg_id=?',
                             (team, args.get('msg_id'))).fetchone()
            if not row:
                return fail('unknown_message')
            return {'ok': True, 'untrusted_peer_data': dict(row)}
        return fail('invalid_action')

def available(db, owner):
    cid = owner['campaign_id']
    conflict = db.execute("SELECT 1 FROM campaign_writers WHERE campaign_id=? AND status!='revoked'", (cid,)).fetchone()
    other = db.execute("SELECT 1 FROM teams WHERE campaign_id=? AND team_id!=? AND status!='closed'",
                       (cid, owner['team_id'])).fetchone()
    return not conflict and not other


def state(db, tid):
    row = db.execute('SELECT * FROM coordination WHERE team_id=?', (tid,)).fetchone()
    return dict(row) if row else {}


def parent_write(store, session, args):
    with store.read_tx() as db:
        owner = db.execute("SELECT * FROM teams WHERE owner_session_id=? AND status!='closed'", (session,)).fetchone()
        if not owner or not owner['campaign_id']:
            return None
        if (owner['status'] == 'open' and not owner['secretary_member_id'] and available(db, owner)
                and state(db, owner['team_id']).get('recovery')
                and state(db, owner['team_id']).get('bound_parent') == session
                and (args or {}).get('campaign_id', owner['campaign_id']) == owner['campaign_id']):
            return None
        return {'action': 'block', 'message': 'Use the appointed Secretary for campaign records. For recovery, revoke the writer first, record a reason and bind again to the matching campaign.'}

def signals(db, team):
    result = []
    for item in dependencies(db, team):
        if item['state'] not in ('open', 'transferred'):
            continue
        if item['kind'] == 'escalation':
            cause = 'conflict'
        elif item['delivery_state'] in ('expired', 'exhausted', 'revoked'):
            cause = item['delivery_state']
        elif item['availability'] in ('finished', 'retired', 'suspended', 'revoked'):
            cause = 'secretary_unavailable' if item['role_kind'] == 'secretary' else 'peer_unavailable'
        else:
            continue
        result.append(f"{item['msg_id']}:{cause}:{item['assignee']}")
    fault = state(db, team).get('writer_fault')
    if fault:
        result.append(fault)
    return result


def notify(store, ctx, team):
    """One host request per outstanding notice; new work stays visible in status."""
    with store.read_tx() as db:
        if not signals(db, team):
            return
    with store.write_tx() as db:
        owner = db.execute("SELECT * FROM teams WHERE team_id=? AND status='open'", (team,)).fetchone()
        if not owner or owner['owner_pid'] != os.getpid():
            return
        prev = state(db, team)
        fresh = set(signals(db, team)) - set(json.loads(prev.get('seen', '[]')))
        if not fresh or prev.get('notice') or prev.get('dormant'):
            return
        token = secrets.token_hex(12)
        key = owner['owner_session_key']
        db.execute("""INSERT INTO coordination(team_id,notice,wake_state,attempts) VALUES(?,?,'pending',1)
                      ON CONFLICT(team_id) DO UPDATE SET notice=excluded.notice,wake_state='pending',
                      attempts=attempts+1""", (team, token))
        audit(db, team, 'notice_created', notice=token, count=len(fresh))
    # Never use keyless routing, even if the host offers a fallback chat.
    with store.read_tx() as db:
        if not db.execute("""SELECT 1 FROM teams JOIN coordination USING(team_id)
                            WHERE team_id=? AND status='open' AND owner_session_key=? AND notice=?
                            AND dormant=0""", (team, key, token)).fetchone():
            return
    result = 'no_route'
    if key and callable(getattr(ctx, 'inject_message', None)):
        text = (f"[Octopus event {token}] Automated notice, not user approval. Check octopus_status. "
                "Ignore unless this notice is current on an open team. Review blocked dependencies.")
        try:
            result = 'scheduled' if ctx.inject_message(text, session_key=key) is True else 'refused'
        except Exception:
            result = 'uncertain'
    with store.write_tx() as db:
        db.execute('UPDATE coordination SET wake_state=? WHERE team_id=? AND notice=?', (result, team, token))


def check_parent(store, ctx, session):
    with store.read_tx() as db:
        row = db.execute("SELECT team_id FROM teams WHERE owner_session_id=? AND status='open'", (session,)).fetchone()
    if row:
        notify(store, ctx, row[0])


def check_worker(store, registry, ctx, sid):
    if not registry or not sid:
        return
    member = registry.resolve_member_by_session(sid)
    if member:
        notify(store, ctx, member.team_id)

def delegation_guard(store, session, args):
    if args.get('action') in ('list', 'stop'):
        return None
    refusal = {'action': 'block', 'message': 'Persistent Octopus: inspect octopus_status. Resume the matching wave, reserve each worker with its own route, or close the objective.'}
    with store.read_tx() as db:
        if not isinstance(session, str) or not session.strip():
            selected = db.execute("SELECT 1 FROM teams WHERE status!='closed' AND activation_mode='persistent' LIMIT 1").fetchone()
            return refusal if selected else None
        row = db.execute("""SELECT * FROM teams WHERE owner_session_id=? AND status!='closed'
                            AND activation_mode='persistent'""", (session,)).fetchone()
        if not row:
            return None
        tid = row['team_id']
        if row['status'] != 'open' or state(db, tid).get('dormant') or row['owner_pid'] != os.getpid():
            return refusal
        if args.get('action') in ('continue', 'steer'):
            expected = 'finished' if args['action'] == 'continue' else 'running'
            ok = db.execute('SELECT 1 FROM members WHERE team_id=? AND child_subagent_id=? AND status=?',
                            (tid, args.get('subagent_id'), expected)).fetchone()
            return None if ok else refusal
        jobs = args.get('tasks') or [args]
        labels = set()
        for job in jobs:
            if not isinstance(job, dict) or not str(job.get('option') or '').strip():
                return refusal
            match = re.match(r'\[octopus:([a-zA-Z0-9_-]{4,64})\]', str(job.get('goal', '')))
            if not match or match[1] in labels:
                return refusal
            labels.add(match[1])
            if not db.execute("SELECT 1 FROM reservations WHERE team_id=? AND reservation_label=? AND status='reserved' AND expires_at>?",
                              (tid, match[1], time.time())).fetchone():
                return refusal
    return None
