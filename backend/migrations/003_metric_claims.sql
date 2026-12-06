-- Sharded privacy metric claims: branch catalog, per-branch privacy balance
-- and immutable claim reports (including assembled/reused reports).

CREATE TABLE privacy_branches (
    version_key text NOT NULL,
    branch_id text NOT NULL,
    run_id uuid NOT NULL REFERENCES runs(id),
    label text NOT NULL,
    member_ids jsonb NOT NULL CHECK (jsonb_typeof(member_ids) = 'array'),
    size integer NOT NULL CHECK (size > 0),
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (version_key, branch_id)
);

-- Durable privacy quota per model version and branch.  The balance is shared
-- by every claiming team and survives shifts and process restarts.
CREATE TABLE privacy_ledgers (
    version_key text NOT NULL,
    branch_id text NOT NULL,
    balance numeric(14,4) NOT NULL DEFAULT 0 CHECK (balance >= 0),
    spent numeric(14,4) NOT NULL DEFAULT 0 CHECK (spent >= 0),
    claim_count integer NOT NULL DEFAULT 0,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (version_key, branch_id)
);

CREATE TABLE metric_claims (
    id uuid PRIMARY KEY,
    run_id uuid NOT NULL REFERENCES runs(id),
    version_key text NOT NULL,
    actor_id uuid NOT NULL REFERENCES users(id),
    request_key text,
    fingerprint text NOT NULL,
    piece text,
    kind text NOT NULL CHECK (kind IN ('fresh', 'assembled')),
    noise_scope text NOT NULL CHECK (noise_scope IN ('branch', 'piece', 'assembly')),
    mode text NOT NULL,
    epsilon numeric(10,4) NOT NULL CHECK (epsilon > 0),
    seed bigint,
    status text NOT NULL DEFAULT 'succeeded' CHECK (status IN ('succeeded', 'rejected')),
    scope jsonb NOT NULL,
    blocks jsonb NOT NULL,
    raw_counts jsonb NOT NULL,
    noisy_counts jsonb NOT NULL,
    metrics jsonb NOT NULL,
    noise jsonb NOT NULL,
    reused boolean NOT NULL DEFAULT false,
    assembled_from jsonb NOT NULL DEFAULT '[]'::jsonb,
    charges jsonb NOT NULL DEFAULT '[]'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (actor_id, request_key)
);

CREATE INDEX metric_claims_version ON metric_claims (version_key, created_at DESC, id DESC);
CREATE INDEX metric_claims_run ON metric_claims (run_id, created_at DESC, id DESC);
CREATE INDEX metric_claims_actor ON metric_claims (actor_id, created_at DESC, id DESC);
CREATE INDEX privacy_branches_run ON privacy_branches (run_id);
