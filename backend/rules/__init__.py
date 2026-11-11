"""
backend/rules — versioned, immutable trading-rule definitions (IRON_CONDOR_V1).

  status.py     the evaluation status enum (APPROVED / REJECTED_*)
  schema.py     frozen StrategyTemplate / EntryProfile / RuleVersion + hashing
  registry.py   the canonical versions, loaded from definitions/*.toml
  models.py     NEW tables: rule_version, rule_evaluation, shadow_position, shadow_mark
  store.py      register (immutable), register_all, record_evaluation
  evaluate.py   evaluate_session: fixed-order gates → first failing status

Rules are not runtime settings: they live in definitions/, not config.toml,
and every change is a new version.  Paper / shadow only — nothing here places
an order.
"""
