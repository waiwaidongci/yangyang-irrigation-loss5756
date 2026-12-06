"""PostgreSQL access for sharded privacy metric claims and branch ledgers."""
from decimal import Decimal
from uuid import uuid4

from psycopg.types.json import Jsonb

CLAIM_SUMMARY = (
    "id, run_id, version_key, actor_id, request_key, fingerprint, piece, kind, "
    "noise_scope, mode, epsilon::float8 AS epsilon, seed, status, reused, "
    "assembled_from, charges, created_at"
)


def upsert_branches(conn, version_key, run_id, branches):
    for branch in branches:
        conn.execute(
            """INSERT INTO privacy_branches(version_key, branch_id, run_id, label, member_ids, size)
               VALUES (%s,%s,%s,%s,%s,%s)
               ON CONFLICT (version_key, branch_id) DO UPDATE
               SET run_id = EXCLUDED.run_id, label = EXCLUDED.label,
                   member_ids = EXCLUDED.member_ids, size = EXCLUDED.size""",
            (version_key, branch["branch_id"], run_id, branch["label"],
             Jsonb(branch["member_ids"]), branch["size"]),
        )


def list_branches(conn, version_key):
    return conn.execute(
        "SELECT branch_id, label, member_ids, size FROM privacy_branches "
        "WHERE version_key=%s ORDER BY branch_id", (version_key,)
    ).fetchall()


def ledger_map(conn, version_key, branch_ids):
    if not branch_ids:
        return {}
    rows = conn.execute(
        "SELECT branch_id, balance::float8 AS balance, spent::float8 AS spent, claim_count "
        "FROM privacy_ledgers WHERE version_key=%s AND branch_id = ANY(%s)",
        (version_key, list(branch_ids)),
    ).fetchall()
    return {row["branch_id"]: row for row in rows}


def ensure_ledger(conn, version_key, branch_id, default_balance):
    conn.execute(
        """INSERT INTO privacy_ledgers(version_key, branch_id, balance)
           VALUES (%s,%s,%s) ON CONFLICT (version_key, branch_id) DO NOTHING""",
        (version_key, branch_id, Decimal(str(default_balance))),
    )


def reserve_charges(conn, version_key, charges, default_balance):
    """Atomically reserve every branch charge for one piece.

    All ledger rows are locked in branch-id order and every balance is checked
    before any deduction, so an insufficient branch aborts the whole piece
    with zero partial charges.  Returns the list of short branches.
    """
    branch_ids = [branch_id for branch_id, _cost in charges]
    for branch_id in branch_ids:
        ensure_ledger(conn, version_key, branch_id, default_balance)

    rows = conn.execute(
        """SELECT branch_id, balance FROM privacy_ledgers
           WHERE version_key=%s AND branch_id = ANY(%s)
           ORDER BY branch_id FOR UPDATE""",
        (version_key, branch_ids),
    ).fetchall()
    balances = {row["branch_id"]: Decimal(row["balance"]) for row in rows}

    shortages = []
    for branch_id, cost in charges:
        required = Decimal(str(cost))
        if balances.get(branch_id, Decimal(0)) < required:
            shortages.append({
                "branch_id": branch_id,
                "required": float(required),
                "balance": float(balances.get(branch_id, Decimal(0))),
            })
    if shortages:
        return shortages

    for branch_id, cost in charges:
        amount = Decimal(str(cost))
        conn.execute(
            """UPDATE privacy_ledgers
               SET balance = balance - %s, spent = spent + %s,
                   claim_count = claim_count + 1, updated_at = now()
               WHERE version_key=%s AND branch_id=%s""",
            (amount, amount, version_key, branch_id),
        )
    return []


def set_budget(conn, version_key, branch_id, balance=None, delta=None, default_balance=0):
    ensure_ledger(conn, version_key, branch_id, default_balance)
    if balance is not None:
        row = conn.execute(
            """UPDATE privacy_ledgers SET balance=%s, updated_at=now()
               WHERE version_key=%s AND branch_id=%s
               RETURNING balance::float8 AS balance, spent::float8 AS spent, claim_count""",
            (Decimal(str(balance)), version_key, branch_id),
        ).fetchone()
    else:
        row = conn.execute(
            """UPDATE privacy_ledgers SET balance = GREATEST(balance + %s, 0), updated_at=now()
               WHERE version_key=%s AND branch_id=%s
               RETURNING balance::float8 AS balance, spent::float8 AS spent, claim_count""",
            (Decimal(str(delta)), version_key, branch_id),
        ).fetchone()
    return row


def insert_claim(conn, payload):
    return conn.execute(
        f"""INSERT INTO metric_claims(
                id, run_id, version_key, actor_id, request_key, fingerprint, piece, kind,
                noise_scope, mode, epsilon, seed, status, scope, blocks, raw_counts,
                noisy_counts, metrics, noise, reused, assembled_from, charges)
            VALUES (%(id)s,%(run_id)s,%(version_key)s,%(actor_id)s,%(request_key)s,%(fingerprint)s,
                    %(piece)s,%(kind)s,%(noise_scope)s,%(mode)s,%(epsilon)s,%(seed)s,%(status)s,
                    %(scope)s,%(blocks)s,%(raw_counts)s,%(noisy_counts)s,%(metrics)s,%(noise)s,
                    %(reused)s,%(assembled_from)s,%(charges)s)
            ON CONFLICT (actor_id, request_key) DO NOTHING
            RETURNING {CLAIM_SUMMARY}""",
        {**payload, "id": uuid4(),
         "scope": Jsonb(payload["scope"]), "blocks": Jsonb(payload["blocks"]),
         "raw_counts": Jsonb(payload["raw_counts"]), "noisy_counts": Jsonb(payload["noisy_counts"]),
         "metrics": Jsonb(payload["metrics"]), "noise": Jsonb(payload["noise"]),
         "assembled_from": Jsonb(payload["assembled_from"]), "charges": Jsonb(payload["charges"]),
         "epsilon": Decimal(str(payload["epsilon"]))},
    ).fetchone()


def find_by_key(conn, actor_id, request_key):
    if request_key is None:
        return None
    return conn.execute(
        f"SELECT {CLAIM_SUMMARY}, scope, blocks, raw_counts, noisy_counts, metrics, noise "
        "FROM metric_claims WHERE actor_id=%s AND request_key=%s",
        (actor_id, request_key),
    ).fetchone()


def retrieve(conn, claim_id):
    return conn.execute(
        f"SELECT {CLAIM_SUMMARY}, scope, blocks, raw_counts, noisy_counts, metrics, noise "
        "FROM metric_claims WHERE id=%s", (claim_id,),
    ).fetchone()


def latest(conn, run_id, limit, offset):
    if run_id is None:
        return conn.execute(
            f"SELECT {CLAIM_SUMMARY} FROM metric_claims ORDER BY created_at DESC, id DESC "
            "LIMIT %s OFFSET %s", (limit, offset),
        ).fetchall()
    return conn.execute(
        f"SELECT {CLAIM_SUMMARY} FROM metric_claims WHERE run_id=%s "
        "ORDER BY created_at DESC, id DESC LIMIT %s OFFSET %s",
        (run_id, limit, offset),
    ).fetchall()


def version_reports(conn, version_key):
    """All successful claims of a version, oldest first, with full payloads."""
    return conn.execute(
        """SELECT id, created_at, kind, reused, assembled_from, blocks
           FROM metric_claims
           WHERE version_key=%s AND status='succeeded'
           ORDER BY created_at ASC, id ASC""",
        (version_key,),
    ).fetchall()
