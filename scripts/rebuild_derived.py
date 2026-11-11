"""
scripts/rebuild_derived.py — repair derived data after the Nov 2026 integrity audit.

Raw exchange data (chain_row prices, OI, volumes) is never modified.  This only
re-derives what was computed from bad inputs:

  1. chain_snapshot rows marked "ok" that contain no chain at all (requests for
     expiries that do not exist) are relabelled "failed".
  2. daily_ohlc is brought up to date and mid-session bars are corrected.
  3. Effective time-to-expiry is recomputed with the corrected holiday
     calendar; where it changed, forward / IV / greeks are re-solved.
  4. Every feature_snapshot (realized vol, VRP, IV rank, regime, ...) is
     recomputed in chronological order from price history as it stood at
     that snapshot.

Usage (from the irondesk/ directory):
    python -m scripts.rebuild_derived --db data/irondesk.db [--dry-run] [--limit N]

Take a backup first:  sqlite3 data/irondesk.db ".backup data/backup.db"
"""
from __future__ import annotations
import argparse
import datetime as dt
import sys
import time

from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import sessionmaker

from backend.db.models import (
    ChainRow, ChainSnapshot as SnapModel, DailyOHLC, FeatureSnapshot,
)
from backend.quant import pricing
from backend.feed.ohlc import fetch_daily_ohlc
from backend.quant.pipeline import compute_quant_for_snapshot, _compute_and_persist_features
from backend.settings import get_settings


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--dry-run", action="store_true", help="report what would change, write nothing")
    ap.add_argument("--limit", type=int, default=0, help="only process the newest N snapshots (testing)")
    ap.add_argument("--skip-ohlc", action="store_true")
    ap.add_argument("--requant", action="store_true",
                    help="re-solve forward/IV/greeks on every snapshot even when time-to-expiry "
                         "is unchanged (use after a pricing-convention change, e.g. vega units)")
    args = ap.parse_args(argv)

    cfg = get_settings()
    engine = create_engine(f"sqlite:///{args.db}", connect_args={"check_same_thread": False, "timeout": 60})

    @event.listens_for(engine, "connect")
    def _pragma(conn, _):
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=60000")

    if not args.dry_run:
        # The ORM models may name nullable columns a DB created before them
        # lacks (H2: chain_snapshot.data_ts_ist / fetched_ts_ist).  Additive
        # and idempotent; the app does the same at startup.
        from backend.db.migrate import ensure_additive_columns
        for col in ensure_additive_columns(engine):
            print(f"[migrate] added column {col}")

    Session = sessionmaker(bind=engine, autoflush=False)
    quant_kw = dict(
        r=cfg.quant.r, q=cfg.quant.q, min_price=cfg.quant.min_option_price,
        max_spread_pct_atm=cfg.quant.max_spread_pct_atm,
        max_spread_pct_wing=cfg.quant.max_spread_pct_wing,
        solver_iv_lo=cfg.quant.solver_iv_lo, solver_iv_hi=cfg.quant.solver_iv_hi,
        regimes_cfg=cfg.regimes, features_cfg=cfg.features,
    )

    with Session() as s:
        # ── 1. empty "ok" snapshots ──────────────────────────────────────────
        empty_sql = (
            "FROM chain_snapshot WHERE status='ok' AND NOT EXISTS "
            "(SELECT 1 FROM chain_row r WHERE r.snapshot_id = chain_snapshot.id)"
        )
        n_empty = s.execute(text("SELECT COUNT(*) " + empty_sql)).scalar()
        by_exp = s.execute(text("SELECT expiry, COUNT(*) " + empty_sql + " GROUP BY expiry")).all()
        print(f"[1] empty 'ok' snapshots: {n_empty}  {dict(by_exp)}")
        if not args.dry_run and n_empty:
            s.execute(text(
                "UPDATE chain_snapshot SET status='failed' WHERE status='ok' AND NOT EXISTS "
                "(SELECT 1 FROM chain_row r WHERE r.snapshot_id = chain_snapshot.id)"
            ))
            s.execute(text(
                "DELETE FROM feature_snapshot WHERE snapshot_id IN "
                "(SELECT id FROM chain_snapshot WHERE status='failed')"
            ))
            s.commit()

        # ── 2. daily OHLC ────────────────────────────────────────────────────
        if not args.skip_ohlc:
            sym = cfg.symbols.symbol
            df = fetch_daily_ohlc(sym, days=1300)
            ins = upd = 0
            for rec in df.to_dict("records"):
                cur = s.get(DailyOHLC, (sym, rec["date"]))
                if cur is None:
                    ins += 1
                    if not args.dry_run:
                        s.add(DailyOHLC(symbol=sym, date=rec["date"], open=rec["open"],
                                        high=rec["high"], low=rec["low"], close=rec["close"]))
                elif any(abs((getattr(cur, k) or 0.0) - rec[k]) > 0.011 for k in ("open", "high", "low", "close")):
                    upd += 1
                    if not args.dry_run:
                        cur.open, cur.high, cur.low, cur.close = rec["open"], rec["high"], rec["low"], rec["close"]
            if not args.dry_run:
                s.commit()
            last = df["date"].iloc[-1] if not df.empty else None
            print(f"[2] daily bars: +{ins} new, {upd} corrected, source ends {last}")
            if df.empty:
                print("    !! no price history available — aborting before features are rebuilt")
                return 2

        # ── 3 + 4. time-to-expiry, IVs, features ─────────────────────────────
        q = s.query(SnapModel.id).filter(SnapModel.status == "ok").order_by(SnapModel.ts_ist.asc(), SnapModel.id.asc())
        ids = [i for (i,) in q.all()]
        if args.limit:
            ids = ids[-args.limit:]
        print(f"[3] recomputing {len(ids)} snapshots ...")
        t0 = time.time()
        n_dte = n_feat = n_err = 0
        for n, sid in enumerate(ids, 1):
            snap = s.get(SnapModel, sid)
            try:
                expiry = dt.date.fromisoformat(str(snap.expiry)[:10])
                ww = snap.weekend_weight if snap.weekend_weight is not None else cfg.quant.weekend_weight
                # same stamp as main._stamp_and_persist: weighted trading time
                # to the 15:30 expiry close including today's remaining session
                new_eff = pricing.time_to_expiry(
                    str(snap.ts_ist), expiry,
                    convention=pricing.T_TRADING_WEIGHTED, weekend_weight=ww,
                )
                changed = snap.dte_eff is None or abs(new_eff - snap.dte_eff) > 1e-9
                changed = changed or args.requant
                if args.dry_run:
                    n_dte += changed
                    continue
                s.query(FeatureSnapshot).filter(FeatureSnapshot.snapshot_id == sid).delete()
                s.flush()
                if changed:
                    snap.dte_eff = new_eff
                    s.flush()
                    compute_quant_for_snapshot(sid, s, **quant_kw)
                    n_dte += 1
                else:
                    rows = s.query(ChainRow).filter(ChainRow.snapshot_id == sid).all()
                    _compute_and_persist_features(sid, snap, rows, s,
                                                  regimes_cfg=cfg.regimes, features_cfg=cfg.features)
                n_feat += 1
            except Exception as exc:          # keep going; report at the end
                n_err += 1
                s.rollback()
                print(f"    snapshot {sid}: {exc!r}")
            if n % 100 == 0:
                s.commit()
                s.expunge_all()
            if n % 1000 == 0:
                print(f"    {n}/{len(ids)}  ({time.time() - t0:.0f}s)")
                sys.stdout.flush()
        if not args.dry_run:
            s.commit()
        verb = "would change" if args.dry_run else "re-solved"
        print(f"[3] time-to-expiry {verb} on {n_dte} snapshots; features rebuilt on {n_feat}; errors {n_err}; {time.time() - t0:.0f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
