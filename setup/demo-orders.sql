-- Demo data for the Kai embedded starter: two tenants ("acme" and "globex") in one database.
--
-- WHERE TO RUN THIS
--   Hosted Kaizen connects to your database over the internet, so it must be a
--   publicly reachable Postgres (Neon, Supabase, Amazon RDS, ...). A database on
--   localhost will not work. Use a new, empty database, then run:
--
--     psql -X -v ON_ERROR_STOP=1 "<your admin connection string>" -f setup/demo-orders.sql
--
--   (-X skips your personal psql settings; ON_ERROR_STOP=1 stops at the first error.)
--   You can also paste this file into your provider's SQL editor.
--
-- Everything runs in one transaction: if any step fails, nothing is changed.
-- Every name is written as public.<name>, so the script does not depend on your search_path.

BEGIN;

-- 1. A shared lookup table. It has no tenant_id: every tenant sees the same rows.
CREATE TABLE public.order_statuses (
  code  text PRIMARY KEY,
  label text NOT NULL
);

INSERT INTO public.order_statuses (code, label) VALUES
  ('P', 'Pending'),
  ('S', 'Shipped'),
  ('C', 'Cancelled');

-- 2. A tenant-owned table. Every row belongs to exactly one tenant.
CREATE TABLE public.orders (
  id          integer PRIMARY KEY,
  tenant_id   text NOT NULL,              -- "acme" or "globex"
  customer    text NOT NULL,
  status_code text NOT NULL REFERENCES public.order_statuses (code),
  amount_usd  numeric(10, 2) NOT NULL,
  ordered_at  date NOT NULL
);

CREATE INDEX orders_tenant_id_idx ON public.orders (tenant_id);

INSERT INTO public.orders (id, tenant_id, customer, status_code, amount_usd, ordered_at) VALUES
  -- acme: 5 orders worth $1,790.00
  (1, 'acme',   'Road Runner Supplies', 'S',  420.00, '2026-10-02'),
  (2, 'acme',   'Coyote Labs',          'S',  180.00, '2026-10-09'),
  (3, 'acme',   'Desert Freight',       'P',  650.00, '2026-10-21'),
  (4, 'acme',   'Coyote Labs',          'C',   90.00, '2026-11-03'),
  (5, 'acme',   'Mesa Outfitters',      'S',  450.00, '2026-11-15'),
  -- globex: 4 orders worth $9,400.00
  (6, 'globex', 'Springfield Power',    'S', 5200.00, '2026-10-05'),
  (7, 'globex', 'Cypress Creek Co',     'P', 1900.00, '2026-10-18'),
  (8, 'globex', 'Hammock District',     'S', 2100.00, '2026-11-07'),
  (9, 'globex', 'Springfield Power',    'C',  200.00, '2026-11-20');

-- 3. A read-only role for Kaizen to connect as. It cannot log in yet (see step 6).
--    Roles belong to the whole database server, not to one database. If a role
--    named kai_readonly already exists, this line fails and nothing is changed.
--    That is on purpose: check what the existing role is used for before reusing it.
CREATE ROLE kai_readonly NOLOGIN;

-- 4. Row Level Security: the database itself refuses to return another tenant's rows.
--    Kaizen sets app.current_tenant for each query's transaction. If it is not
--    set, current_setting(..., true) returns NULL and the policy matches no rows.
ALTER TABLE public.orders ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.orders FORCE ROW LEVEL SECURITY;  -- apply the policy to the table owner too

--    The policy names its role (TO kai_readonly) instead of applying to everyone.
--    Any other role has no policy at all, and with RLS on that means no rows.
--    (Superusers and BYPASSRLS roles skip RLS, which is why Kaizen must not be one.)
CREATE POLICY tenant_isolation ON public.orders
  FOR SELECT
  TO kai_readonly
  USING (tenant_id = current_setting('app.current_tenant', true));

--    TRUST NOTE: this policy believes whatever app.current_tenant says. That is
--    safe only because Kaizen, a trusted client, sets it with SET LOCAL for one
--    transaction at a time, after proving the SQL. Anyone who can run their own
--    SQL as kai_readonly can also run SET and choose any tenant. Never hand this
--    role, or a way to run arbitrary SQL through it, to untrusted users.

-- 5. Privileges: start from nothing, then allow only what Kai needs. Keep it
--    that way: no writes, no table ownership, no BYPASSRLS.
REVOKE CREATE ON SCHEMA public FROM PUBLIC;  -- nobody creates objects here by default (already so on Postgres 15+)
REVOKE ALL ON TABLE public.orders, public.order_statuses FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO kai_readonly;
GRANT SELECT ON TABLE public.orders, public.order_statuses TO kai_readonly;

--    Safety check. On Postgres 14 and older, the REVOKE CREATE above only prints a
--    WARNING if you do not own schema public, and the role could still create tables.
--    Stop here (and undo everything) rather than leave a "read-only" role that can write.
DO $$
BEGIN
  IF has_schema_privilege('kai_readonly', 'public', 'CREATE') THEN
    RAISE EXCEPTION 'kai_readonly can still create objects in schema public. Run this script as the owner of schema public, or use Postgres 15 or newer.';
  END IF;
END
$$;

COMMIT;

-- 6. LAST STEP, BY HAND, in psql: let the role log in and give it a long random
--    password of your own. \password asks for it without showing it, so it never
--    sits in your shell or SQL history. Then connect Kaizen as this role.
--
--      ALTER ROLE kai_readonly WITH LOGIN;
--      \password kai_readonly
--
-- 7. CHECK IT (optional). Connect as kai_readonly and run these one by one:
--
--      SELECT count(*) FROM public.orders;                    -- 0: no tenant set, so no rows
--
--      BEGIN;
--      SET LOCAL app.current_tenant = 'acme';
--      SELECT count(*), sum(amount_usd) FROM public.orders;   -- 5 | 1790.00
--      SET LOCAL app.current_tenant = 'globex';
--      SELECT count(*), sum(amount_usd) FROM public.orders;   -- 4 | 9400.00
--      COMMIT;
--
--      INSERT INTO public.order_statuses VALUES ('X', 'Test');  -- ERROR: permission denied for table order_statuses
--      DELETE FROM public.orders;                               -- ERROR: permission denied for table orders
