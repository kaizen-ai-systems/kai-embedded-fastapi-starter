"""One-time setup: tell Kaizen which column separates tenants in the demo database.

Run it once, after setting KAIZEN_API_KEY and KAIZEN_SOURCE_ID:

    python setup/tenant_policy.py

Saving a policy again replaces the old one and invalidates tenant tokens minted under it.
"""

import os

from kaizen import AkumaTenantPolicyInput, KaizenClient, KaizenError


def main() -> None:
    api_key = os.getenv("KAIZEN_API_KEY")
    source_id = os.getenv("KAIZEN_SOURCE_ID")
    base_url = os.getenv("KAIZEN_API_BASE_URL") or "https://api.kaizenaisystems.com"
    if not api_key or not source_id:
        raise SystemExit("Set KAIZEN_API_KEY and KAIZEN_SOURCE_ID first (see .env.example).")

    policy = AkumaTenantPolicyInput(
        mode="column_scope",  # tenants share tables and are told apart by one column...
        tenant_column="tenant_id",  # ...named tenant_id...
        tenant_value_type="text",  # ...holding text values like "acme"
        rls_session_setting="app.current_tenant",  # what the RLS policy in demo-orders.sql reads
        shared_reference_tables=["public.order_statuses"],  # no tenant_id: same rows for everyone
    )
    with KaizenClient(api_key=api_key, base_url=base_url) as owner:
        saved = owner.akuma.upsert_tenant_policy(source_id, policy)
    print(f"Tenant policy saved for source {saved.source_id} (revision {saved.policy_revision}).")


if __name__ == "__main__":
    try:
        main()
    except KaizenError as error:
        # A 404 here means tenant scoping is not enabled for your Kaizen environment,
        # or the source ID is wrong.
        status = "no response" if error.status is None else f"HTTP {error.status}"
        raise SystemExit(f"Could not save the tenant policy: {error} ({status})") from None
