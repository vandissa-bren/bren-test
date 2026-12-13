"""
court_use.py  --  13 Dec 2026

How many courts each session really uses, from the court grid.

PlayByPoint doesn't say which courts a published programme session runs on
(draft_court_ids is empty once a session is published: 0 of 7,659 lessons on
13 Dec). But the court-hire read (court_free.py, ins_court_hire) records, for
every half-hour at each venue, how many courts the venue's own sessions take
("programmed"). This shares each slot's programmed courts among the sessions
running in it, in proportion to their places, and takes the median over a
session's slots:

    courts = median over its half-hours of  programmed x capacity / capacity of all sessions then

A session with no programmed courts in any of its slots (the grid doesn't show
that venue's sessions, or we didn't read it) gets no figure, and the caller
keeps its estimate from capacity (courts_used). Values are rounded to whole
courts, at least 1.
"""
from __future__ import annotations

import numpy as np
import pandas as pd


def courts_from_grid(f: pd.DataFrame, ch: pd.DataFrame | None, tz="Australia/Melbourne") -> pd.Series:
    """f: sessions with fid, starts_at (tz-aware), dur_h, capacity.
    ch: court-hire rows (fid, slot_date, slot_start, programmed).
    Returns courts per session (index of f), NaN where the grid can't say."""
    out = pd.Series(np.nan, index=f.index)
    if ch is None or ch.empty or f.empty or "programmed" not in ch:
        return out
    g = ch.dropna(subset=["programmed"]).copy()
    g["fid"] = g["fid"].astype(int)
    g["slot"] = pd.to_datetime(g["slot_date"].astype(str).str[:10] + " " + g["slot_start"].astype(str).str[:5])
    prog = g.groupby(["fid", "slot"])["programmed"].max()

    s = f[["fid", "starts_at", "capacity"]].copy()
    s["dur"] = f["dur_h"] if "dur_h" in f else 1.0
    s = s.dropna(subset=["fid", "starts_at"])
    s["fid"] = s["fid"].astype(int)
    s["dur"] = s["dur"].fillna(1.0).clip(0.5, 6)
    s["capacity"] = s["capacity"].fillna(0).clip(lower=0)
    start = s["starts_at"].dt.tz_convert(tz).dt.tz_localize(None).dt.floor("30min")
    n = np.ceil(s["dur"] * 2).astype(int).clip(lower=1)
    rows = s.loc[s.index.repeat(n)].copy()
    rows["sess"] = rows.index
    rows["slot"] = start.loc[rows.index].values + pd.to_timedelta(rows.groupby(level=0).cumcount() * 30, unit="min")
    rows = rows.reset_index(drop=True)
    rows["programmed"] = [prog.get((a, b), np.nan) for a, b in zip(rows["fid"], rows["slot"])]
    rows = rows.dropna(subset=["programmed"])
    if rows.empty:
        return out
    tot = rows.groupby(["fid", "slot"])["capacity"].transform("sum")
    cnt = rows.groupby(["fid", "slot"])["capacity"].transform("size")
    share = np.where(tot > 0, rows["programmed"] * rows["capacity"] / tot.where(tot > 0, 1),
                     rows["programmed"] / cnt)
    rows["share"] = share
    med = rows.groupby("sess")["share"].median()
    med = med[med > 0]
    out.loc[med.index] = np.maximum(1, np.round(med.values))
    return out
