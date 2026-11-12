"""
backend/rules — versioned, immutable trading-rule definitions (IRON_CONDOR_V1).

  status.py     the evaluation status enum (APPROVED / REJECTED_*)
  schema.py     frozen StrategyTemplate / EntryProfile / RuleVersion + hashing
  registry.py   the canonical versions, loaded from definitions/*.toml
  models.py     NEW tables: rule_version, rule_evaluation, shadow_position, shadow_mark,
                shadow_ledger (S3), experiment_run, experiment_session (S5)
  store.py      register (immutable), register_all, record_evaluation
  evaluate.py   evaluate_session: fixed-order gates → first failing status
  select.py     S2 strike / wing selection on stored chains
  costs_dated.py S3 date-effective cost schedule (definitions/costs_in_fo.toml)
  exits.py      S3 exit rules on one mark (pure)
  marks.py      S3 marks from stored bhavcopy / snapshots
  ledger.py     S3 independent per-variant shadow ledgers
  experiment.py S5 experiment runner (experiment_run / experiment_session; daily + live tiers)
  reports.py    S5 read-only funnel / frequency / monthly / performance / selection / export
  paper.py      S5 daily paper evaluation at the paper rule version's decision time
                (15:00 for version 2) + 15-min paper marks (scheduler jobs)

Rules are not runtime settings: they live in definitions/, not config.toml,
and every change is a new version.  Paper / shadow only — nothing here places
an order.
"""
