# SYNC: duplicated file — the two copies must stay byte-identical.
#   canonical : <opspro>/Analysis/nlth_edp_aggregate.py
#               (encrypted into opspro.bin; used by the batch AggregateNlthSuite command)
#   generated : <STKO>/external_solvers/STKOEdpMonitor/nlth_edp_aggregate.py
#               (on disk; imported flatly by the PyMpc-free EDP-monitor viewer,
#                which cannot read the encrypted copy)
# Edit ONLY the canonical file, then run STKO/build_utils/install_opspro.py to
# regenerate the on-disk copy. Do not hand-edit the generated copy.
"""
nlth_edp_aggregate.py
---------------------
PURE cross-suite aggregation of the per-run ``.edp`` records the EDP observers
write (see edp_observer.py / emit_recorders.emit_edp_observer). Turns the scalar
demands of every run into the statistics the three NLTH-suite methodologies need:

  * **code** — one nominal intensity: per-EDP mean / std / median / 16-84
    fractiles + envelope over the record set.
  * **ida** — a shared grid of intensity levels (the same records scaled up):
    per-level fractiles + collapse fraction, the per-record IM-EDP "spaghetti"
    curves, and a lognormal collapse fragility.
  * **msa** — a stripe per intensity level (different records per level):
    per-stripe fractiles + collapse fraction + the same fragility fit.

The design boundary (see references/NLTH_IDA_MSA_EDP_plan.md): this module reads
ONLY the ``.edp`` records + the suite manifest (``runs.json``). WHICH producer
wrote the ``.edp`` (the run-time Tcl actor now, a ``.mpco`` post-process later)
is irrelevant here. The same ``aggregate()`` feeds both a batch report and a
future real-time monitor (called on partial records on a timer).

NO PyMpc / STKO — run the self-test headless with::

    python opspro/Analysis/nlth_edp_aggregate.py

``aggregate(records, manifest, ...)`` is the tested core; ``read_edp_records`` /
``load_manifest`` are the thin disk face (the manifest shape is what the Phase-1
suite runner must write into ``runs.json``: one entry per run with its subdir,
method, im, record_id and level_index).
"""
import json
import math
import os
import re

# completion tolerance: a run whose last converged pseudo-time reached its
# expected end (t_last >= t_end - eps) finished; otherwise it stopped early
# (non-convergence / collapse).
_EPS_T = 1.0e-6

# Drift-type EDPs: ratios, so a bare collapse threshold (0.10 = 10 %) means the
# same thing in every unit system. Any other EDP (an acceleration, a force) has
# units, and a bare number compared with it would depend on the model's units.
_DIMENSIONLESS = frozenset(("IDR", "IDR_dyn", "RIDR", "RDR"))

_DEFAULT_THRESHOLD = 0.10

# (dimension, SI factor) of the units a collapse threshold and the schema-2
# records may use. 'g' is resolved with the gravity the records carry.
_SI = {
    "1": ("ratio", 1.0), "": ("ratio", 1.0), "-": ("ratio", 1.0),
    "m/s^2": ("accel", 1.0), "cm/s^2": ("accel", 1e-2), "mm/s^2": ("accel", 1e-3),
    "in/s^2": ("accel", 0.0254), "ft/s^2": ("accel", 0.3048),
    "m/s": ("vel", 1.0), "cm/s": ("vel", 1e-2), "mm/s": ("vel", 1e-3),
    "in/s": ("vel", 0.0254), "ft/s": ("vel", 0.3048),
    "m": ("length", 1.0), "cm": ("length", 1e-2), "mm": ("length", 1e-3),
    "in": ("length", 0.0254), "ft": ("length", 0.3048),
    "N": ("force", 1.0), "kN": ("force", 1e3), "MN": ("force", 1e6),
    "lbf": ("force", 4.4482216152605), "kip": ("force", 4448.2216152605),
    "tf": ("force", 9806.65),
    "N*m": ("moment", 1.0), "kN*m": ("moment", 1e3), "MN*m": ("moment", 1e6),
}
for _u in [u for u in _SI if "^2" in u]:
    _SI[_u.replace("^2", "**2")] = _SI[_u]


def _base_name(key):
    """'edp_story:IDR' -> 'IDR' (keys qualified by read_edp_records)."""
    return key.rsplit(":", 1)[-1]


def _is_dimensionless(key, units=None):
    """A drift-type EDP: by name ('IDR', 'edp_story:IDR', 'L:story.IDR' of an
    .mpco extraction) or by a declared unit '1' / '-'."""
    base = _base_name(key)
    if base in _DIMENSIONLESS or base.rsplit(".", 1)[-1] in _DIMENSIONLESS:
        return True
    return (units or {}).get(key) in ("1", "-")


# --------------------------------------------------------------------------- #
# small stats (no numpy)
# --------------------------------------------------------------------------- #
def _percentile(sorted_vals, p):
    """Linear-interpolated percentile ``p`` in [0, 100] of a sorted, non-empty
    list."""
    n = len(sorted_vals)
    if n == 1:
        return sorted_vals[0]
    r = (p / 100.0) * (n - 1)
    lo = int(math.floor(r))
    hi = int(math.ceil(r))
    if lo == hi:
        return sorted_vals[lo]
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (r - lo)


def _stats(vals):
    """mean / std (population) / min / max / 16-50-84 fractiles of *vals*, or
    None when empty."""
    if not vals:
        return None
    s = sorted(float(v) for v in vals)
    n = len(s)
    mean = sum(s) / n
    var = sum((v - mean) ** 2 for v in s) / n
    return {
        "n": n,
        "mean": mean,
        "std": math.sqrt(var),
        "min": s[0],
        "max": s[-1],
        "median": _percentile(s, 50),
        "p16": _percentile(s, 16),
        "p50": _percentile(s, 50),
        "p84": _percentile(s, 84),
    }


def _norm_cdf(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


# --------------------------------------------------------------------------- #
# lognormal collapse fragility (binomial MLE, Baker 2015) — grid + refine
# --------------------------------------------------------------------------- #
def _fit_fragility(level_counts):
    """``[(im, n, z_collapsed), ...]`` -> ``{theta, beta, im, p_collapse}`` or
    None. Fits a lognormal collapse fragility by maximum likelihood of the
    per-stripe binomial counts (handles censoring naturally, unlike moment-of-
    collapse-IM). A 2-parameter (median theta, dispersion beta) coarse grid then
    a local refine — cheap and robust for the handful of levels a suite has."""
    pts = [(float(im), int(n), int(z)) for (im, n, z) in level_counts
           if im > 0.0 and n > 0]
    if len(pts) < 2:
        return None
    ims = [im for im, _n, _z in pts]
    im_lo, im_hi = min(ims), max(ims)

    def negll(theta, beta):
        ll = 0.0
        for im, n, z in pts:
            p = _norm_cdf(math.log(im / theta) / beta)
            p = min(max(p, 1e-12), 1.0 - 1e-12)
            ll += z * math.log(p) + (n - z) * math.log(1.0 - p)
        return -ll

    best = [None, im_lo, 0.4]   # [negll, theta, beta]

    def scan(t0, t1, b0, b1, nt, nb):
        for it in range(nt):
            theta = t0 * (t1 / t0) ** (it / (nt - 1))
            for ib in range(nb):
                beta = b0 + (b1 - b0) * ib / (nb - 1)
                v = negll(theta, beta)
                if best[0] is None or v < best[0]:
                    best[0], best[1], best[2] = v, theta, beta

    scan(im_lo * 0.5, im_hi * 2.0, 0.05, 1.2, 60, 40)
    scan(best[1] * 0.8, best[1] * 1.25,
         max(0.02, best[2] * 0.6), best[2] * 1.5, 40, 40)
    theta, beta = best[1], best[2]
    xs = sorted(set(ims))
    return {
        "theta": theta,
        "beta": beta,
        "im": xs,
        "p_collapse": [_norm_cdf(math.log(x / theta) / beta) for x in xs],
    }


# --------------------------------------------------------------------------- #
# the aggregator (pure)
# --------------------------------------------------------------------------- #
def _threshold_value(thr, key, units, g):
    """A collapse threshold given as ``{magnitude, unit}`` -> (the value in the
    unit the records give *key* in, None), or (None, reason)."""
    try:
        mag = float(thr["magnitude"])
        unit = str(thr.get("unit", "")).strip()
    except (KeyError, TypeError, ValueError, AttributeError):
        return None, "collapse_threshold must be a number or {magnitude, unit}"
    rec_unit = (units or {}).get(key, (units or {}).get(_base_name(key)))
    if rec_unit is None:
        return None, ("the records give no unit for '{}' (schema-1 .edp)"
                      .format(key))
    rec = _SI.get(str(rec_unit))
    if rec is None:
        return None, "unknown record unit '{}' of '{}'".format(rec_unit, key)
    if unit == "g":
        # the records' g is in the model's acceleration unit, i.e. rec_unit
        if rec[0] != "accel":
            return None, "a threshold in g needs an acceleration EDP"
        if not g:
            return None, "a threshold in g needs the records' gravity"
        return mag * float(g), None
    thr_u = _SI.get(unit)
    if thr_u is None:
        return None, "unknown unit '{}' in collapse_threshold".format(unit)
    if thr_u[0] != rec[0]:
        return None, "'{}' is not a unit of '{}' ({})".format(unit, key, rec_unit)
    return mag * thr_u[1] / rec[1], None


def _signed_peak_names(runs, names, reduce_tags):
    """EDPs whose statistics are taken on the MAGNITUDE: those the records tag
    'maxabs' (schema 2), and, when untagged, those whose peaks change sign
    across the runs (an axis_peak 'maxabs' of schema 1 keeps the sign of the
    peak, so a mean of signed peaks of a symmetric response tends to zero)."""
    out = []
    for name in names:
        tag = reduce_tags.get(name)
        if tag == "maxabs":
            out.append(name)
            continue
        if tag in ("max", "min"):
            continue
        vals = [float(r["edps"][name]) for r in runs if name in r["edps"]]
        if any(v < 0.0 for v in vals) and any(v > 0.0 for v in vals):
            out.append(name)
    return out


# --------------------------------------------------------------------------- #
# run states
# --------------------------------------------------------------------------- #
STATE_COMPLETED = "completed"          # reached the end of its record
STATE_COLLAPSED_EDP = "collapsed_edp"  # an EDP observer stopped it (collapse stop)
STATE_STOPPED = "stopped"              # the solver gave up before the end
STATE_ABORTED = "aborted"              # ended before the end of its record
                                       # without the solver failing to converge:
                                       # an input error, a missing licence, a
                                       # killed or crashed process. Not a collapse.
STATE_PENDING = "pending"              # queued or still running
RUN_STATES = (STATE_COMPLETED, STATE_COLLAPSED_EDP, STATE_STOPPED,
              STATE_ABORTED, STATE_PENDING)

# what the solver log says, when the .edp alone cannot tell
LOG_DIVERGED = "diverged"
LOG_COLLAPSE_STOP = "collapse_stop"


def classify_run(rec, status, log):
    """The state of one run from what it left on disk.

    *rec*    : its merged ``.edp`` record (``read_edp_records``) or None.
    *status* : its ``run_status.json`` (``{"state": "queued" | "running" |
               "ended", "exit_code": int, ...}``) or None (a suite written
               before the runner wrote one).
    *log*    : ``solver_log_outcome`` of its ``solver.log`` ('' when silent).

    The exit code is not trusted: OpenSees exits 0 also when an analysis
    fails, so the record and the log decide."""
    state = (status or {}).get("state")
    if rec is not None:
        if rec.get("collapse"):
            return STATE_COLLAPSED_EDP
        if rec.get("completed"):
            return STATE_COMPLETED
    if state in ("queued", "running"):
        return STATE_PENDING
    if log == LOG_COLLAPSE_STOP:
        return STATE_COLLAPSED_EDP
    if log == LOG_DIVERGED:
        return STATE_STOPPED
    if rec is not None:
        # An .edp that stops short of its end. With no status (an older suite)
        # nothing else is known: the solver gave up, as before. With a chain
        # that says it ended and a log that shows no failure, the process was
        # killed or crashed: that says nothing about the structure.
        return STATE_STOPPED if status is None else STATE_ABORTED
    if status is None and log == "":
        # nothing ran here yet (or a suite older than run_status.json whose run
        # never started)
        return STATE_PENDING
    return STATE_ABORTED


def aggregate(records, manifest, *, edp="IDR", collapse_drift=None,
              collapse_threshold=None, step=None, states=None):
    """Cross-suite aggregation.

    *records*  : ``{subdir: {"edps": {name: value}, "t_last": float,
                 "t_end": float}}`` - one merged record per run (all its
                 ``.edp`` files folded together by ``read_edp_records``, which
                 also adds ``completed``, ``units``, ``g``, ``reduce`` and
                 ``warnings`` when it knows them).
    *manifest* : ``{subdir: {"im": float, "method": "code"|"ida"|"msa",
                 "record_id": int, "level_index": int, "set_name": str,
                 "step": str}}``.

    *edp* drives the collapse test and the IDA curves (default 'IDR'). A run is
    'collapsed' when it did not complete (t_last < t_end) OR its *edp* reached
    the collapse threshold. The threshold is *collapse_threshold* (alias
    *collapse_drift*, default 0.10): a bare number for a drift-type EDP (IDR,
    RDR, ...), ``{magnitude, unit}`` for one with units; when it cannot be
    applied, only completion decides and ``collapse_rule`` says so.

    Runs of different (step, method) are never pooled: the first group is
    aggregated at the top level and every group is in ``groups``; *step*
    (name or id) selects one. EDP statistics are conditioned on NON-collapse;
    collapse is carried separately in ``collapse_fraction`` and the fragility
    fit; the ``code`` method also reports whether the check is valid.

    *states* (``{subdir: state}``, see ``classify_run``; ``aggregate_dir``
    reads them) decides which runs count: a 'pending' run is left out (it may
    still finish), an 'aborted' one too (it says nothing about the structure),
    a 'stopped' one is a collapse even when it left no ``.edp``, and a
    'collapsed_edp' one is a collapse whatever the threshold. Without
    *states*, a run with no record is dropped and the record decides."""
    if collapse_threshold is None:
        collapse_threshold = (_DEFAULT_THRESHOLD if collapse_drift is None
                              else collapse_drift)
    warnings = []
    runs = []
    left_out = {STATE_PENDING: [], STATE_ABORTED: []}
    for subdir, meta in manifest.items():
        rec = records.get(subdir)
        state = (states or {}).get(subdir)
        if state in left_out:
            left_out[state].append(subdir)
            continue
        if rec is None:
            if state != STATE_STOPPED:
                warnings.append("run '{}' has no .edp record -> dropped"
                                .format(subdir))
                continue
            # stopped before its first converged NLTH step: a collapse
            rec = {"edps": {}, "t_last": 0.0, "t_end": 0.0, "completed": False}
        edps = dict(rec.get("edps", {}) or {})
        t_last = float(rec.get("t_last", 0.0) or 0.0)
        t_end = float(rec.get("t_end", 0.0) or 0.0)
        completed = rec.get("completed")
        if completed is None:
            completed = (t_end <= 0.0) or (t_last >= t_end - _EPS_T)
        if state is None:
            state = (STATE_COLLAPSED_EDP if rec.get("collapse") else
                     STATE_COMPLETED if completed else STATE_STOPPED)
        if state in (STATE_STOPPED, STATE_COLLAPSED_EDP):
            completed = False
        im = meta.get("im", meta.get("level", meta.get("total_factor", 1.0)))
        runs.append({
            "subdir": subdir,
            "im": float(im if im is not None else 1.0),
            "method": meta.get("method", "code"),
            "step": meta.get("step"),
            "step_id": meta.get("step_id"),
            "record_id": meta.get("record_id"),
            "level_index": meta.get("level_index"),
            "set_name": meta.get("set_name", ""),
            "im_type": meta.get("im_type") or "scale_factor",
            "im_unit": meta.get("im_unit") or "",
            "T1": meta.get("T1"),
            "factor": meta.get("factor"),
            "sa_t1_unscaled": meta.get("sa_t1_unscaled"),
            "edps": edps,
            "completed": bool(completed),
            "state": state,
            "units": rec.get("units"),
            "g": rec.get("g"),
            "reduce": rec.get("reduce") or {},
            "profiles": rec.get("profiles") or {},
        })
        for w in rec.get("warnings", []) or []:
            warnings.append("run '{}': {}".format(subdir, w))
    if left_out[STATE_PENDING]:
        warnings.append("{} run(s) still queued or running, left out: {}".format(
            len(left_out[STATE_PENDING]), ", ".join(left_out[STATE_PENDING])))
    if left_out[STATE_ABORTED]:
        warnings.append("{} run(s) ended without analysing (input error, "
                        "licence, killed process), left out and NOT counted as "
                        "collapses: {} (see their solver.log)".format(
                            len(left_out[STATE_ABORTED]),
                            ", ".join(left_out[STATE_ABORTED])))

    if step is not None:
        sel = str(step)
        runs = [r for r in runs
                if str(r["step"]) == sel or str(r["step_id"]) == sel]
        if not runs:
            warnings.append("no run belongs to step '{}'".format(step))

    groups = []
    for r in runs:
        key = (r["step"], r["method"])
        for g in groups:
            if g[0] == key:
                g[1].append(r)
                break
        else:
            groups.append((key, [r]))
    if not groups:
        groups = [((None, "code"), [])]

    results = [_aggregate_group(grp, edp, collapse_threshold)
               for _key, grp in groups]
    out = dict(results[0])
    out["warnings"] = warnings + out["warnings"]
    if len(results) > 1:
        out["warnings"].append(
            "the suite holds {} (step, method) groups, never pooled: the top "
            "level is step '{}' ({}); every group is in 'groups' (pass 'step' "
            "to choose)".format(len(results), groups[0][0][0], groups[0][0][1]))
        out["groups"] = results
    return out


#: the per-floor / per-storey members of a floor_story profile, and the scalar
#: one (the roof drift); 'z' / 'z_storey' are the elevations they sit at
_PROFILE_LISTS = ("IDR", "RIDR", "PFA", "PFV")
_PROFILE_SCALARS = ("RDR",)


def _profile_stats(runs, gravity=None):
    """``{observer: {direction: {"z", "z_storey", EDP: [stats per floor or
    storey], "RDR": stats}}}`` over *runs* (the non-collapsed runs of one
    level), or {} when no run carries a profile. A floor where some run has no
    value is counted over the runs that have one. With *gravity*, 'PFA_g'."""
    acc = {}
    for r in runs:
        for obs, prof in (r.get("profiles") or {}).items():
            for d, body in (prof or {}).items():
                if not isinstance(body, dict):
                    continue
                slot = acc.setdefault(obs, {}).setdefault(d, {
                    "z": body.get("z"), "z_storey": body.get("z_storey"),
                    "lists": {}, "scalars": {}})
                for e in _PROFILE_LISTS:
                    vals = body.get(e)
                    if not isinstance(vals, list):
                        continue
                    cols = slot["lists"].setdefault(e, [])
                    while len(cols) < len(vals):
                        cols.append([])
                    for i, v in enumerate(vals):
                        if isinstance(v, (int, float)) and not isinstance(v, bool):
                            cols[i].append(float(v))
                for e in _PROFILE_SCALARS:
                    v = body.get(e)
                    if isinstance(v, (int, float)) and not isinstance(v, bool):
                        slot["scalars"].setdefault(e, []).append(float(v))
    out = {}
    for obs, dirs in acc.items():
        for d, slot in dirs.items():
            body = {"z": slot["z"]}
            if slot["z_storey"] is not None:
                body["z_storey"] = slot["z_storey"]
            for e, cols in slot["lists"].items():
                body[e] = [_stats(c) for c in cols]
                if e == "PFA" and gravity:
                    body["PFA_g"] = [_stats([v / gravity for v in c]) for c in cols]
            for e, vals in slot["scalars"].items():
                body[e] = _stats(vals)
            out.setdefault(obs, {})[d] = body
    return out


def profile_rows(result):
    """The rows of ``edp_aggregate_profiles.csv``: one per (IM level,
    observer, direction, EDP, floor or storey) with its elevation and the
    median / 16 / 84 % fractiles over the non-collapsed runs of that level."""
    rows = [["im", "observer", "direction", "edp", "index", "z", "n",
             "median", "p16", "p84"]]
    for lv in result.get("levels", []) or []:
        for obs, dirs in sorted((lv.get("profile_stats") or {}).items()):
            for d, body in sorted(dirs.items()):
                for e in sorted(k for k in body if k not in ("z", "z_storey")):
                    val = body[e]
                    seq = val if isinstance(val, list) else [val]
                    zs = (body.get("z_storey") if e in ("IDR", "RIDR")
                          else body.get("z") if isinstance(val, list) else None)
                    for i, st in enumerate(seq):
                        if st is None:
                            continue
                        z = zs[i] if isinstance(zs, list) and i < len(zs) else ""
                        rows.append(["{:g}".format(lv["im"]), obs, d, e, str(i),
                                     "" if z == "" else "{:g}".format(float(z)),
                                     str(st["n"]), "{:g}".format(st["median"]),
                                     "{:g}".format(st["p16"]),
                                     "{:g}".format(st["p84"])])
    return rows


def _aggregate_group(runs, edp, collapse_threshold):
    """``aggregate`` of runs sharing one (step, method)."""
    warnings = []
    method = runs[0]["method"] if runs else "code"
    step = runs[0]["step"] if runs else None
    im_type = runs[0].get("im_type", "scale_factor") if runs else "scale_factor"
    im_unit = runs[0].get("im_unit", "") if runs else ""
    t1s = sorted({r.get("T1") for r in runs if r.get("T1") is not None})

    # --- units (schema 2) / derived PFA in g ---------------------------------
    units = {}
    gravity = None
    reduce_tags = {}
    for r in runs:
        units.update(r["units"] or {})
        reduce_tags.update(r["reduce"])
        if r["g"]:
            gravity = float(r["g"])
    if runs and not units:
        warnings.append("the .edp records carry no units (schema 1): every "
                        "EDP is in the model's units, PFA in the model's "
                        "acceleration unit (not in g)")
    if gravity:
        for r in runs:
            for k in list(r["edps"]):
                if _base_name(k) == "PFA":
                    r["edps"][k + "_g"] = float(r["edps"][k]) / gravity

    edp_names = sorted({k for r in runs for k in r["edps"]})

    # --- signed peaks -> magnitude -------------------------------------------
    magnitude = _signed_peak_names(runs, edp_names, reduce_tags)
    if magnitude:
        for r in runs:
            for k in magnitude:
                if k in r["edps"]:
                    r["edps"][k] = abs(float(r["edps"][k]))
        untagged = [k for k in magnitude if reduce_tags.get(k) != "maxabs"]
        if untagged:
            warnings.append("signed peaks of {} change sign across the runs: "
                            "their statistics are on the magnitude"
                            .format(", ".join(untagged)))

    # --- collapse rule --------------------------------------------------------
    has_drive = any(edp in r["edps"] for r in runs)
    threshold = None
    if not has_drive:
        if runs:
            warnings.append("no run records the collapse EDP '{}': collapse = "
                            "the run stopped early (completion only)".format(edp))
    elif isinstance(collapse_threshold, dict):
        threshold, why = _threshold_value(collapse_threshold, edp, units,
                                          gravity)
        if why:
            warnings.append("collapse threshold not applied: " + why)
    elif isinstance(collapse_threshold, (int, float)) and not isinstance(
            collapse_threshold, bool):
        if _is_dimensionless(edp, units):
            threshold = float(collapse_threshold)
        else:
            warnings.append("collapse threshold {:g} not applied: '{}' has units, "
                            "give the threshold as {{magnitude, unit}} "
                            "(completion only)".format(collapse_threshold, edp))
    rule = "completion_or_threshold" if threshold is not None else "completion_only"
    for r in runs:
        drive = r["edps"].get(edp)
        over = threshold is not None and drive is not None and float(drive) >= threshold
        r["collapsed"] = (not r["completed"]) or over
        r["reason"] = ("collapse_stop" if r["state"] == STATE_COLLAPSED_EDP
                       else "stopped" if not r["completed"]
                       else ("threshold" if over else ""))
        if has_drive and drive is None and r["completed"]:
            warnings.append("run '{}' does not record '{}'".format(r["subdir"], edp))
    if method == "ida":
        # A record that collapsed at an intensity stays collapsed at every
        # higher one: a run above it that happened to finish (a numerical
        # 'resurrection', a different path through the softening branch) is
        # not a structure that survives the stronger shaking.
        by_rec = {}
        for r in runs:
            by_rec.setdefault(r["record_id"], []).append(r)
        lifted = []
        for pts in by_rec.values():
            first = min((r["im"] for r in pts if r["collapsed"]), default=None)
            if first is None:
                continue
            for r in pts:
                if r["im"] > first and not r["collapsed"]:
                    r["collapsed"] = True
                    r["reason"] = "collapsed_below"
                    lifted.append(r["subdir"])
        if lifted:
            warnings.append(
                "{} run(s) finished above the intensity at which their record had "
                "already collapsed: counted as collapsed ({})".format(
                    len(lifted), ", ".join(lifted[:5])
                    + (", ..." if len(lifted) > 5 else "")))

    # --- per-IM-level cross-sectional stats (the shared kernel) -------------
    by_im = {}
    for r in runs:
        by_im.setdefault(round(r["im"], 9), []).append(r)
    levels = []
    for im in sorted(by_im):
        grp = by_im[im]
        n = len(grp)
        ncol = sum(1 for r in grp if r["collapsed"])
        stats = {}
        for name in edp_names:
            vals = [r["edps"][name] for r in grp
                    if (not r["collapsed"]) and name in r["edps"]]
            st = _stats(vals)
            if st is not None:
                stats[name] = st
        level = {
            "im": im, "n": n, "n_collapsed": ncol,
            "collapse_fraction": (ncol / n) if n else 0.0,
            "edp_stats": stats,
        }
        prof = _profile_stats([r for r in grp if not r["collapsed"]], gravity)
        if prof:
            level["profile_stats"] = prof
        levels.append(level)

    out = {
        "method": method, "step": step, "edp": edp, "edp_names": edp_names,
        # what the IM of the levels, the curves and the fragility is
        "im_type": im_type, "im_unit": im_unit,
        "T1": t1s[0] if len(t1s) == 1 else (t1s or None),
        "collapse_drift": threshold if threshold is not None else collapse_threshold,
        "collapse_threshold": collapse_threshold,
        "collapse_rule": rule,
        "magnitude_edps": magnitude,
        "units": units or None, "g": gravity,
        "n_runs": len(runs),
        "levels": levels, "curves": None, "fragility": None,
        "runs": [{"subdir": r["subdir"], "im": r["im"],
                  "record_id": r["record_id"], "set_name": r["set_name"],
                  "completed": r["completed"], "collapsed": r["collapsed"],
                  "state": r["state"], "reason": r["reason"]} for r in runs],
        "warnings": warnings,
    }

    # --- code: is the check valid? -------------------------------------------
    if method == "code":
        bad = [r for r in runs if r["collapsed"]]
        uncond = {}
        for name in edp_names:
            st = _stats([r["edps"][name] for r in runs if name in r["edps"]])
            if st is not None:
                uncond[name] = st
        out["code_check"] = {
            "valid": bool(runs) and not bad,
            "reason": "" if not bad else (
                "{} of {} run(s) collapsed or stopped ({}): the mean over the "
                "set is not defined; 'edp_stats' exclude them".format(
                    len(bad), len(runs), ", ".join(
                        "{} ({})".format(r["set_name"] or r["subdir"], r["reason"])
                        for r in bad))),
            "unconditioned_stats": uncond,
        }
        if bad:
            warnings.append("code check NOT valid: " + out["code_check"]["reason"])

    # --- IDA spaghetti: one IM-EDP curve per record, across its levels ------
    if method == "ida":
        by_rec = {}
        for r in runs:
            by_rec.setdefault(r["record_id"], []).append(r)
        curves = []
        for rid in sorted(by_rec, key=lambda x: (x is None, x)):
            pts = sorted(by_rec[rid], key=lambda r: r["im"])
            collapse_im = next((r["im"] for r in pts if r["collapsed"]), None)
            curves.append({
                "record_id": rid,
                "set_name": pts[0]["set_name"] if pts else "",
                "points": [dict({"im": r["im"]},
                                **{n: r["edps"].get(n) for n in edp_names})
                           for r in pts],
                "collapse_im": collapse_im,
            })
        out["curves"] = curves

    # --- collapse fragility (ida / msa) -------------------------------------
    if method in ("ida", "msa"):
        total_col = sum(l["n_collapsed"] for l in levels)
        total_n = sum(l["n"] for l in levels)
        if total_col == 0:
            warnings.append("no run collapsed -> no fragility fit (raise the "
                            "intensity or lower the collapse threshold)")
        elif total_col == total_n:
            warnings.append("every run collapsed -> no fragility fit")
        else:
            frag = _fit_fragility([(l["im"], l["n"], l["n_collapsed"])
                                   for l in levels])
            if frag is None:
                warnings.append("fragility fit needs >= 2 IM levels")
            out["fragility"] = frag
    return out


# --------------------------------------------------------------------------- #
# disk face (the manifest shape is Phase-1's runs.json contract)
# --------------------------------------------------------------------------- #
def read_edp_records(out_base):
    """Scan ``out_base/<run>/`` for ``*.edp`` files and MERGE them per run
    directory into ``{subdir_basename: {"edps", "t_last", "t_end",
    "completed", "files", "units", "g", "reduce", "warnings"}}`` (each observer
    writes its own ``.edp``; a run's record is their union).

    A key written by two files of one run (two observers both named 'IDR') is
    kept from both, as ``<file stem>:<key>``, instead of one overwriting the
    other. The run is complete only if EVERY file reached its own end, and its
    ``t_last`` / ``t_end`` are those of the file furthest from its end."""
    out = {}
    try:
        names = os.listdir(out_base)
    except OSError:
        return out
    for name in names:
        sub = os.path.join(out_base, name)
        if not os.path.isdir(sub):
            continue
        files = []
        for f in sorted(os.listdir(sub)):
            if not f.endswith(".edp"):
                continue
            try:
                with open(os.path.join(sub, f), "r") as fh:
                    rec = json.load(fh)
            except (OSError, ValueError):
                continue
            files.append((f, rec))
        if not files:
            continue
        count = {}
        for _f, rec in files:
            for k in (rec.get("edps", {}) or {}):
                count[k] = count.get(k, 0) + 1
        merged = {"edps": {}, "t_last": 0.0, "t_end": 0.0, "completed": True,
                  "files": {}, "units": {}, "g": None, "reduce": {},
                  "warnings": []}
        worst = None
        dup = sorted(k for k, c in count.items() if c > 1)
        if dup:
            merged["warnings"].append(
                "key(s) {} written by more than one .edp: kept as "
                "'<file>:<key>'".format(", ".join(dup)))
        for f, rec in files:
            stem = f[:-4]
            units = rec.get("units") or {}
            reduce_ = rec.get("reduce") or {}
            for k, v in (rec.get("edps", {}) or {}).items():
                key = "{}:{}".format(stem, k) if k in dup else k
                merged["edps"][key] = v
                if k in units:
                    merged["units"][key] = units[k]
                if k in reduce_:
                    merged["reduce"][key] = reduce_[k]
            if rec.get("g"):
                merged["g"] = float(rec["g"])
            if rec.get("collapse") is True:
                # an observer's collapse stop ended the run
                merged["collapse"] = True
            if isinstance(rec.get("profile"), dict):
                # per floor / storey values, by observer (file stem)
                merged.setdefault("profiles", {})[stem] = rec["profile"]
            t_last = float(rec.get("t_last", 0.0) or 0.0)
            t_end = float(rec.get("t_end", 0.0) or 0.0)
            merged["files"][f] = {"t_last": t_last, "t_end": t_end}
            done = (t_end <= 0.0) or (t_last >= t_end - _EPS_T)
            if not done:
                merged["completed"] = False
            deficit = (t_end - t_last) if t_end > 0.0 else -1.0
            if worst is None or deficit > worst:
                worst = deficit
                merged["t_last"], merged["t_end"] = t_last, t_end
        if not merged["units"]:
            merged["units"] = None
        out[name] = merged
    return out


def load_manifest(out_base):
    """Read the suite ``runs.json`` into ``{subdir_basename: meta}``. Accepts
    either a bare list of run entries or ``{"runs": [...]}``. Each entry is keyed
    by the basename of its ``subdir``; ``im`` is taken from 'im' / 'level' /
    'total_factor' (in that order), ``record_id`` from 'record_id' / 'set_index'.
    This is the contract the Phase-1 runner must satisfy when it writes
    runs.json."""
    path = os.path.join(out_base, "runs.json")
    try:
        with open(path, "r") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    entries = data.get("runs", data) if isinstance(data, dict) else data
    out = {}
    for e in (entries or []):
        if not isinstance(e, dict):
            continue
        sub = e.get("subdir", "")
        key = os.path.basename(str(sub).replace("\\", "/").rstrip("/"))
        if not key:
            continue
        im = e.get("im", e.get("level", e.get("total_factor", 1.0)))
        out[key] = {
            "im": float(im if im is not None else 1.0),
            "method": e.get("method", "code"),
            "step": e.get("step"),
            "step_id": e.get("step_id"),
            "record_id": e.get("record_id", e.get("set_index")),
            "level_index": e.get("level_index"),
            "set_name": e.get("set_name", ""),
            # the intensity measure the levels are in (B5): a bare factor, or
            # Sa(T1) in g with the T1 it was computed at
            "im_type": e.get("im_type") or "scale_factor",
            "im_unit": e.get("im_unit") or "",
            "T1": e.get("T1"),
            "factor": e.get("factor"),
            "sa_t1_unscaled": e.get("sa_t1_unscaled"),
        }
    return out


RUN_STATUS_FILE = "run_status.json"
SOLVER_LOG_FILE = "solver.log"


def read_run_status(run_dir):
    """The ``run_status.json`` the chain script writes into a run directory
    (``{"state": "queued"|"running"|"ended", "exit_code", "started",
    "ended"}``), or None when there is none / it cannot be read (a chain
    killed while writing it)."""
    try:
        with open(os.path.join(run_dir, RUN_STATUS_FILE), "rb") as fh:
            raw = fh.read()
        data = json.loads(_decode_text(raw))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _decode_text(raw):
    """Bytes of a text file written by Windows PowerShell 5.1 (UTF-16 LE with a
    BOM, what Tee-Object and Set-Content write) or by anything else (UTF-8)."""
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16", errors="replace")
    if raw[:3] == b"\xef\xbb\xbf":
        raw = raw[3:]
    return raw.decode("utf-8", errors="replace")


def solver_log_outcome(run_dir, tail_bytes=65536):
    """What the end of a run's ``solver.log`` says: LOG_COLLAPSE_STOP when an
    EDP observer stopped it, LOG_DIVERGED when an analysis step did not
    converge, '' otherwise (finished, or silent, or no log)."""
    path = os.path.join(run_dir, SOLVER_LOG_FILE)
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as fh:
            head = fh.read(4)
            if size > tail_bytes:
                fh.seek(size - tail_bytes)
                # keep a UTF-16 tail on a code-unit boundary
                if head[:2] in (b"\xff\xfe", b"\xfe\xff") and (size - tail_bytes) % 2:
                    fh.read(1)
                body = fh.read()
                if head[:2] in (b"\xff\xfe", b"\xfe\xff"):
                    body = head[:2] + body
            else:
                body = head + fh.read()
    except OSError:
        return ""
    text = _decode_text(body)
    if "STKO EDP collapse stop" in text:
        return LOG_COLLAPSE_STOP
    # the adaptive loops say 'did not converge', the fixed ones 'analysis step
    # N failed at increment K'
    if "did not converge" in text or _FIXED_FAIL.search(text):
        return LOG_DIVERGED
    return ""


_FIXED_FAIL = re.compile(r"analysis step \d+ failed")


def read_run_states(out_base, manifest, records=None):
    """``{subdir: state}`` (see ``classify_run``) for every run of *manifest*."""
    if records is None:
        records = read_edp_records(out_base)
    out = {}
    for subdir in manifest:
        run_dir = os.path.join(out_base, subdir)
        out[subdir] = classify_run(records.get(subdir), read_run_status(run_dir),
                                   solver_log_outcome(run_dir))
    return out


def aggregate_dir(out_base, *, edp="IDR", collapse_drift=None,
                  collapse_threshold=None, step=None):
    """Convenience: ``aggregate`` over a suite output directory on disk."""
    records = read_edp_records(out_base)
    manifest = load_manifest(out_base)
    return aggregate(records, manifest,
                     edp=edp, collapse_drift=collapse_drift,
                     collapse_threshold=collapse_threshold, step=step,
                     states=read_run_states(out_base, manifest, records))


# --------------------------------------------------------------------------- #
# headless self-test
# --------------------------------------------------------------------------- #
def _rec(idr=None, pfa=None, t_last=30.0, t_end=30.0):
    edps = {}
    if idr is not None:
        edps["IDR"] = idr
    if pfa is not None:
        edps["PFA"] = pfa
    return {"edps": edps, "t_last": t_last, "t_end": t_end}


def _selftest():
    failed = []
    total = [0]

    def check(name, cond):
        total[0] += 1
        print(("pass  " if cond else "FAIL  ") + name)
        if not cond:
            failed.append(name)

    # --- code: one nominal IM, mean / envelope / no collapse ----------------
    recs = {"r0": _rec(0.010, 5.0), "r1": _rec(0.020, 7.0), "r2": _rec(0.015, 6.0)}
    man = {k: {"im": 1.0, "method": "code", "record_id": i}
           for i, k in enumerate(recs)}
    a = aggregate(recs, man)
    lv = a["levels"]
    check("code: one level", len(lv) == 1 and lv[0]["n"] == 3)
    check("code: no collapse", lv[0]["n_collapsed"] == 0)
    check("code: IDR mean", abs(lv[0]["edp_stats"]["IDR"]["mean"] - 0.015) < 1e-9)
    check("code: IDR envelope (max)", abs(lv[0]["edp_stats"]["IDR"]["max"] - 0.020) < 1e-9)
    check("code: PFA present", "PFA" in lv[0]["edp_stats"])
    check("code: no fragility", a["fragility"] is None and a["curves"] is None)

    # --- ida: 2 records x 3 levels; record 1 collapses at the top -----------
    recs = {
        "r0_L0": _rec(0.005), "r0_L1": _rec(0.020), "r0_L2": _rec(0.080),
        "r1_L0": _rec(0.006), "r1_L1": _rec(0.030),
        "r1_L2": _rec(0.090, t_last=12.0, t_end=30.0),  # stopped early -> collapse
    }
    man = {}
    for rid in (0, 1):
        for li, im in enumerate((0.5, 1.0, 1.5)):
            man["r{}_L{}".format(rid, li)] = {
                "im": im, "method": "ida", "record_id": rid, "level_index": li,
                "set_name": "rec{}".format(rid)}
    a = aggregate(recs, man, edp="IDR", collapse_drift=0.10)
    lvs = {l["im"]: l for l in a["levels"]}
    check("ida: 3 levels", set(lvs) == {0.5, 1.0, 1.5})
    check("ida: top level 1/2 collapsed",
          lvs[1.5]["n_collapsed"] == 1 and abs(lvs[1.5]["collapse_fraction"] - 0.5) < 1e-9)
    check("ida: lower levels intact",
          lvs[0.5]["n_collapsed"] == 0 and lvs[1.0]["n_collapsed"] == 0)
    check("ida: EDP stats exclude the collapsed run at top",
          lvs[1.5]["edp_stats"]["IDR"]["n"] == 1)
    curves = {c["record_id"]: c for c in a["curves"]}
    check("ida: 2 spaghetti curves", set(curves) == {0, 1})
    check("ida: record 1 collapse_im = 1.5", curves[1]["collapse_im"] == 1.5)
    check("ida: record 0 never collapses", curves[0]["collapse_im"] is None)
    check("ida: fragility fitted", a["fragility"] is not None
          and a["fragility"]["theta"] > 0.0 and a["fragility"]["beta"] > 0.0)
    # resurrection: record 1 collapses at 1.0 but finishes at 1.5 -> collapsed
    recs_r = dict(recs, r1_L1=_rec(0.12), r1_L2=_rec(0.04))
    a = aggregate(recs_r, man, edp="IDR", collapse_drift=0.10)
    lvs = {l["im"]: l for l in a["levels"]}
    check("ida: a run above its record's collapse counts as collapsed",
          lvs[1.0]["n_collapsed"] == 1 and lvs[1.5]["n_collapsed"] == 1
          and lvs[1.5]["edp_stats"]["IDR"]["n"] == 1)
    run = next(r for r in a["runs"] if r["subdir"] == "r1_L2")
    check("ida: ...with its reason, and said",
          run["reason"] == "collapsed_below"
          and any("already collapsed" in w for w in a["warnings"]))
    curves = {c["record_id"]: c for c in a["curves"]}
    check("ida: the curve's collapse_im is the first one", curves[1]["collapse_im"] == 1.0)
    man_m = {k: dict(v, method="msa") for k, v in man.items()}
    a = aggregate(recs_r, man_m, edp="IDR", collapse_drift=0.10)
    check("msa: stripes stay independent (no lifting)",
          {l["im"]: l["n_collapsed"] for l in a["levels"]}[1.5] == 0)

    # --- msa: per-stripe fractiles + fragility from stripe counts -----------
    recs, man = {}, {}
    # 3 stripes; collapse fraction rises with IM: 0/3, 1/3, 2/3
    plan = [(0.4, [0.006, 0.007, 0.008], []),
            (0.8, [0.02, 0.03], [2]),          # index 2 collapses
            (1.2, [0.05], [1, 2])]             # indices 1,2 collapse
    for si, (im, idrs, coll) in enumerate(plan):
        for ri in range(3):
            key = "s{}_r{}".format(si, ri)
            if ri in coll:
                recs[key] = _rec(0.12, t_last=10.0, t_end=30.0)
            elif ri < len(idrs):
                recs[key] = _rec(idrs[ri])
            else:
                continue
            man[key] = {"im": im, "method": "msa", "record_id": ri,
                        "level_index": si, "set_name": "s{}".format(si)}
    a = aggregate(recs, man, edp="IDR", collapse_drift=0.10)
    lvs = {l["im"]: l for l in a["levels"]}
    check("msa: 3 stripes", set(lvs) == {0.4, 0.8, 1.2})
    check("msa: collapse fractions rise",
          lvs[0.4]["n_collapsed"] == 0 and lvs[0.8]["n_collapsed"] == 1
          and lvs[1.2]["n_collapsed"] == 2)
    check("msa: no spaghetti curves", a["curves"] is None)
    check("msa: fragility fitted (theta within IM range)",
          a["fragility"] is not None
          and 0.4 <= a["fragility"]["theta"] <= 1.2 * 2.0)

    # --- missing record is warned, not fatal --------------------------------
    a = aggregate({"r0": _rec(0.01)},
                  {"r0": {"im": 1.0, "method": "code"},
                   "r1": {"im": 1.0, "method": "code"}})
    check("missing record -> warning", any("no .edp" in w for w in a["warnings"]))

    # --- disk: two observers with the same key; a stale / unfinished file ----
    import shutil
    import tempfile
    tmp = tempfile.mkdtemp(prefix="edp_selftest_")
    try:
        def put(run, fname, obj):
            d = os.path.join(tmp, run)
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, fname), "w") as fh:
                json.dump(obj, fh)
        put("run0", "story_x.edp", {"schema": 1, "edps": {"IDR": 0.01, "PFA": 3.0},
                                    "t_last": 31.0, "t_end": 31})
        put("run0", "story_y.edp", {"schema": 1, "edps": {"IDR": 0.02},
                                    "t_last": 31.0, "t_end": 31})
        put("run1", "story_x.edp", {"schema": 1, "edps": {"IDR": 0.01},
                                    "t_last": 31.0, "t_end": 31})
        put("run1", "vbase.edp", {"schema": 1, "edps": {"Vbase": 100.0},
                                  "t_last": 12.0, "t_end": 31})
        recs = read_edp_records(tmp)
        r0, r1 = recs["run0"], recs["run1"]
        check("disk: duplicate key kept from both files",
              r0["edps"].get("story_x:IDR") == 0.01
              and r0["edps"].get("story_y:IDR") == 0.02 and "IDR" not in r0["edps"])
        check("disk: duplicate key warned", any("more than one" in w
                                                for w in r0["warnings"]))
        check("disk: a key in one file only keeps its name", r0["edps"].get("PFA") == 3.0)
        check("disk: run complete only if every file is",
              r0["completed"] and not r1["completed"])
        check("disk: t_last/t_end of the least complete file",
              r1["t_last"] == 12.0 and r1["t_end"] == 31.0)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    # --- groups: two steps in one suite are never pooled ---------------------
    recs = {"a0": _rec(0.01), "a1": _rec(0.02), "b0": _rec(0.05), "b1": _rec(0.06)}
    man = {"a0": {"im": 1.0, "method": "code", "step": "NLTH-X", "step_id": 3},
           "a1": {"im": 1.0, "method": "code", "step": "NLTH-X", "step_id": 3},
           "b0": {"im": 1.0, "method": "ida", "step": "NLTH-Y", "step_id": 4,
                  "record_id": 0},
           "b1": {"im": 2.0, "method": "ida", "step": "NLTH-Y", "step_id": 4,
                  "record_id": 0}}
    a = aggregate(recs, man)
    check("groups: two (step, method) groups", len(a.get("groups") or []) == 2)
    check("groups: top level = first group, not pooled",
          a["method"] == "code" and a["n_runs"] == 2)
    a = aggregate(recs, man, step=4)
    check("groups: step filter by id", a["method"] == "ida" and a["n_runs"] == 2
          and "groups" not in a)
    a = aggregate(recs, man, step="NLTH-X")
    check("groups: step filter by name", a["method"] == "code" and a["n_runs"] == 2)

    # --- collapse rule -------------------------------------------------------
    recs = {"r0": {"edps": {"Vbase": 100.0}, "t_last": 30.0, "t_end": 30.0},
            "r1": {"edps": {"Vbase": 900.0}, "t_last": 10.0, "t_end": 30.0}}
    man = {"r0": {"im": 1.0, "method": "msa", "record_id": 0},
           "r1": {"im": 1.0, "method": "msa", "record_id": 1}}
    a = aggregate(recs, man, edp="IDR")
    check("rule: no driving EDP -> completion_only",
          a["collapse_rule"] == "completion_only"
          and a["levels"][0]["n_collapsed"] == 1)
    a = aggregate(recs, man, edp="Vbase", collapse_drift=0.10)
    check("rule: bare threshold on an EDP with units is not applied",
          a["collapse_rule"] == "completion_only"
          and any("has units" in w for w in a["warnings"])
          and a["levels"][0]["n_collapsed"] == 1)
    recs2 = {k: dict(v, units={"Vbase": "kN"}) for k, v in recs.items()}
    recs2["r0"] = dict(recs2["r0"], t_last=30.0)
    a = aggregate(recs2, man, edp="Vbase",
                  collapse_threshold={"magnitude": 50000.0, "unit": "N"})
    check("rule: threshold with a unit, converted (50 kN)",
          a["collapse_rule"] == "completion_or_threshold"
          and abs(a["collapse_drift"] - 50.0) < 1e-9
          and a["levels"][0]["n_collapsed"] == 2)
    a = aggregate(recs2, man, edp="Vbase",
                  collapse_threshold={"magnitude": 1.0, "unit": "m/s^2"})
    check("rule: threshold of the wrong dimension is refused",
          a["collapse_rule"] == "completion_only"
          and any("not a unit" in w for w in a["warnings"]))
    a = aggregate(recs, man, edp="Vbase",
                  collapse_threshold={"magnitude": 50.0, "unit": "kN"})
    check("rule: threshold with a unit on schema-1 records is refused",
          a["collapse_rule"] == "completion_only"
          and any("no unit" in w for w in a["warnings"]))
    pfa = {"r0": {"edps": {"PFA": 5.0}, "t_last": 30.0, "t_end": 30.0,
                  "units": {"PFA": "m/s^2"}, "g": 9.81},
           "r1": {"edps": {"PFA": 12.0}, "t_last": 30.0, "t_end": 30.0,
                  "units": {"PFA": "m/s^2"}, "g": 9.81}}
    a = aggregate(pfa, man, edp="PFA", collapse_threshold={"magnitude": 1.0,
                                                          "unit": "g"})
    check("rule: threshold in g on an acceleration",
          a["levels"][0]["n_collapsed"] == 1)
    check("units: PFA_g derived from the records' g",
          abs(a["levels"][0]["edp_stats"]["PFA_g"]["max"] - 5.0 / 9.81) < 1e-12)
    loc = {"r0": {"edps": {"L:story.IDR": 0.12, "L:kb": 0.2}, "t_last": 30.0,
                  "t_end": 30.0, "units": {"L:story.IDR": "1", "L:kb": "1/m"}},
           "r1": {"edps": {"L:story.IDR": 0.05, "L:kb": 0.1}, "t_last": 30.0,
                  "t_end": 30.0, "units": {"L:story.IDR": "1", "L:kb": "1/m"}}}
    a = aggregate(loc, man, edp="L:story.IDR", collapse_threshold=0.10)
    check("rule: a bare threshold drives an .mpco drift key (L:story.IDR)",
          a["collapse_rule"] == "completion_or_threshold"
          and a["levels"][0]["n_collapsed"] == 1)
    a = aggregate(loc, man, edp="L:kb", collapse_threshold=0.10)
    check("rule: not on a key with a unit (L:kb in 1/m)",
          a["collapse_rule"] == "completion_only")
    a = aggregate({"r0": _rec(0.01)}, {"r0": {"im": 1.0, "method": "code"}})
    check("units: schema-1 records warned",
          any("no units" in w for w in a["warnings"]))
    a = aggregate({"r0": _rec(0.12), "r1": _rec(0.05)},
                  {"r0": {"im": 1.0, "method": "code"},
                   "r1": {"im": 1.0, "method": "code"}}, collapse_drift=0.10)
    check("rule: collapse_drift alias still drives a drift EDP",
          a["collapse_rule"] == "completion_or_threshold"
          and a["levels"][0]["n_collapsed"] == 1)

    # --- intensity measure (B5) ---------------------------------------------
    a = aggregate({"r0": _rec(0.01), "r1": _rec(0.02)},
                  {"r0": {"im": 0.5, "method": "msa", "record_id": 0,
                          "im_type": "sa_t1", "im_unit": "g", "T1": 0.6475},
                   "r1": {"im": 0.5, "method": "msa", "record_id": 1,
                          "im_type": "sa_t1", "im_unit": "g", "T1": 0.6475}})
    check("im: Sa(T1) type, unit and T1 reported",
          a["im_type"] == "sa_t1" and a["im_unit"] == "g" and a["T1"] == 0.6475)
    a = aggregate({"r0": _rec(0.01)}, {"r0": {"im": 1.0, "method": "code"}})
    check("im: a manifest without IM fields is a scale factor",
          a["im_type"] == "scale_factor" and a["im_unit"] == "" and a["T1"] is None)
    tmp3 = tempfile.mkdtemp()
    try:
        with open(os.path.join(tmp3, "runs.json"), "w") as fh:
            json.dump({"runs": [{"subdir": "a", "im": 0.2, "method": "ida",
                                 "im_type": "sa_t1", "im_unit": "g", "T1": 0.6,
                                 "factor": 0.8, "sa_t1_unscaled": 0.25}]}, fh)
        m = load_manifest(tmp3)["a"]
        check("im: load_manifest reads the IM fields",
              m["im_type"] == "sa_t1" and m["factor"] == 0.8
              and m["sa_t1_unscaled"] == 0.25 and m["T1"] == 0.6)
    finally:
        shutil.rmtree(tmp3, ignore_errors=True)

    # --- code: validity ------------------------------------------------------
    recs = {"r0": _rec(0.010), "r1": _rec(0.020),
            "r2": _rec(0.030, t_last=9.0, t_end=30.0)}
    man = {k: {"im": 1.0, "method": "code", "record_id": i, "set_name": k}
           for i, k in enumerate(recs)}
    a = aggregate(recs, man)
    cc = a["code_check"]
    check("code: a stopped run makes the check not valid",
          cc["valid"] is False and "r2 (stopped)" in cc["reason"])
    check("code: conditioned stats exclude it, unconditioned include it",
          a["levels"][0]["edp_stats"]["IDR"]["n"] == 2
          and cc["unconditioned_stats"]["IDR"]["n"] == 3)
    a = aggregate({"r0": _rec(0.01)}, {"r0": {"im": 1.0, "method": "code"}})
    check("code: all complete -> valid", a["code_check"]["valid"] is True)

    # --- signed peaks --------------------------------------------------------
    recs = {"r0": {"edps": {"IDR": 0.01, "Vbase": 300.0}, "t_last": 1, "t_end": 1},
            "r1": {"edps": {"IDR": 0.01, "Vbase": -300.0}, "t_last": 1, "t_end": 1}}
    man = {k: {"im": 1.0, "method": "code"} for k in recs}
    a = aggregate(recs, man)
    st = a["levels"][0]["edp_stats"]["Vbase"]
    check("signed: untagged peaks of both signs -> magnitude",
          abs(st["mean"] - 300.0) < 1e-9 and "Vbase" in a["magnitude_edps"])
    recs = {k: dict(v, reduce={"Vbase": "max"}) for k, v in recs.items()}
    a = aggregate(recs, man)
    check("signed: a 'max' reduction stays signed",
          abs(a["levels"][0]["edp_stats"]["Vbase"]["mean"]) < 1e-9)

    # --- run states ----------------------------------------------------------
    done = {"edps": {"IDR": 0.01}, "t_last": 30.0, "t_end": 30.0, "completed": True}
    short = {"edps": {"IDR": 0.05}, "t_last": 9.0, "t_end": 30.0, "completed": False}
    stop = dict(short, collapse=True)
    ended = {"state": "ended", "exit_code": 0}
    check("state: completed", classify_run(done, ended, "") == STATE_COMPLETED)
    check("state: collapse stop", classify_run(stop, ended, LOG_COLLAPSE_STOP)
          == STATE_COLLAPSED_EDP)
    check("state: short .edp of an ended run -> stopped",
          classify_run(short, ended, LOG_DIVERGED) == STATE_STOPPED)
    check("state: short .edp of a running run -> pending",
          classify_run(short, {"state": "running"}, "") == STATE_PENDING)
    check("state: no .edp, diverged -> stopped (exit code 0 or not)",
          classify_run(None, ended, LOG_DIVERGED) == STATE_STOPPED)
    check("state: short .edp, ended, silent log -> aborted (killed / crashed)",
          classify_run(short, ended, "") == STATE_ABORTED)
    check("state: no .edp, silent log -> aborted",
          classify_run(None, {"state": "ended", "exit_code": 1}, "") == STATE_ABORTED)
    check("state: queued -> pending",
          classify_run(None, {"state": "queued"}, "") == STATE_PENDING)
    check("state: no status, nothing on disk -> pending (never started)",
          classify_run(None, None, "") == STATE_PENDING)
    check("state: no status, short .edp -> stopped (older suite)",
          classify_run(short, None, "") == STATE_STOPPED)

    recs = {"a": done, "b": done, "c": short, "e": stop}
    man = {k: {"im": 2.0, "method": "msa", "record_id": i, "set_name": k}
           for i, k in enumerate(("a", "b", "c", "d", "e", "f", "g"))}
    states = {"a": STATE_COMPLETED, "b": STATE_COMPLETED, "c": STATE_PENDING,
              "d": STATE_STOPPED, "e": STATE_COLLAPSED_EDP, "f": STATE_ABORTED,
              "g": STATE_PENDING}
    a = aggregate(recs, man, states=states, collapse_threshold=0.5)
    lv = a["levels"][0]
    check("states: pending and aborted left out, stopped-without-.edp counted",
          lv["n"] == 4 and lv["n_collapsed"] == 2)
    reasons = {r["subdir"]: r["reason"] for r in a["runs"]}
    check("states: a collapse stop counts whatever the threshold",
          reasons.get("e") == "collapse_stop" and reasons.get("d") == "stopped")
    check("states: the left-out runs are named",
          any("still queued or running" in w and "c, g" in w for w in a["warnings"])
          and any("NOT counted as collapses: f" in w for w in a["warnings"]))

    # --- disk: run_status.json + UTF-16 solver.log + collapse flag ------------
    tmp2 = tempfile.mkdtemp(prefix="edp_states_")
    try:
        def put(sub, name, data):
            os.makedirs(os.path.join(tmp2, sub), exist_ok=True)
            with open(os.path.join(tmp2, sub, name), "wb") as fh:
                fh.write(data)
        put("r_stop", "x.edp", json.dumps(
            {"edps": {"IDR": 0.12}, "t_last": 9.0, "t_end": 30.0,
             "collapse": True}).encode())
        put("r_stop", RUN_STATUS_FILE, b'{"state":"ended","exit_code":0}')
        put("r_stop", SOLVER_LOG_FILE, "﻿Increment 1\r\nEDP observer x: "
            "COLLAPSE\r\nSTKO EDP collapse stop: IDR >= 0.1\r\n".encode("utf-16-le"))
        put("r_div", RUN_STATUS_FILE, b'{"state":"ended","exit_code":0}')
        put("r_div", SOLVER_LOG_FILE, ("﻿" + "Increment\r\n" * 9000
            + "analysis step 3 did not converge\r\n").encode("utf-16-le"))
        put("r_abort", RUN_STATUS_FILE, b'{"state":"ended","exit_code":1}')
        put("r_abort", SOLVER_LOG_FILE, b"couldn't read file \"main.tcl\"\n")
        put("r_run", RUN_STATUS_FILE, b'{"state":"running","started":"x"}')
        with open(os.path.join(tmp2, "runs.json"), "w") as fh:
            json.dump({"runs": [{"subdir": s, "im": 1.0, "method": "ida",
                                 "record_id": i, "level_index": 0}
                                for i, s in enumerate(("r_stop", "r_div",
                                                       "r_abort", "r_run"))]}, fh)
        recs = read_edp_records(tmp2)
        check("disk: the .edp collapse flag is read",
              recs["r_stop"].get("collapse") is True)
        check("disk: a UTF-16 log tail beyond 64 KB is decoded",
              solver_log_outcome(os.path.join(tmp2, "r_div")) == LOG_DIVERGED)
        put("r_fix", SOLVER_LOG_FILE, b"analysis step 3 failed at increment 12\n")
        check("disk: a fixed-step failure is a divergence too",
              solver_log_outcome(os.path.join(tmp2, "r_fix")) == LOG_DIVERGED)
        shutil.rmtree(os.path.join(tmp2, "r_fix"))
        st = read_run_states(tmp2, load_manifest(tmp2))
        check("disk: the four states", st == {
            "r_stop": STATE_COLLAPSED_EDP, "r_div": STATE_STOPPED,
            "r_abort": STATE_ABORTED, "r_run": STATE_PENDING})
        a = aggregate_dir(tmp2)
        check("disk: aggregate_dir counts the two collapses only",
              a["levels"][0]["n"] == 2 and a["levels"][0]["n_collapsed"] == 2)
    finally:
        import shutil
        shutil.rmtree(tmp2, ignore_errors=True)

    # --- profiles: per-floor stats over the NON-collapsed runs of a level ----
    def _prec(idr, pfa, ridr, t_last=30.0):
        r = _rec(max(idr), max(pfa), t_last=t_last)
        r["profiles"] = {"edp_story": {"X": {
            "z": [0, 3, 6], "z_storey": [3, 6], "IDR": idr, "RIDR": ridr,
            "PFA": pfa, "RDR": max(idr) / 2}}}
        return r
    recs = {"p0": _prec([0.01, 0.02], [1.0, 2.0, 3.0], [0.001, 0.0]),
            "p1": _prec([0.03, 0.04], [2.0, 4.0, 5.0], [0.003, 0.002]),
            "p2": _prec([0.20, 0.30], [9.0, 9.0, 9.0], [0.1, 0.1], t_last=5.0)}
    for r in recs.values():
        r["g"] = 10.0
    man = {k: {"im": 1.0, "method": "ida", "record_id": i, "level_index": 0}
           for i, k in enumerate(recs)}
    a = aggregate(recs, man)
    ps = a["levels"][0].get("profile_stats", {}).get("edp_story", {}).get("X", {})
    check("profile: per-storey IDR over the 2 surviving runs",
          [s["n"] for s in ps.get("IDR", [])] == [2, 2]
          and abs(ps["IDR"][1]["median"] - 0.03) < 1e-12)
    check("profile: per-floor PFA, and PFA_g with the gravity",
          abs(ps["PFA"][2]["max"] - 5.0) < 1e-12
          and abs(ps["PFA_g"][2]["max"] - 0.5) < 1e-12)
    check("profile: elevations and the roof drift scalar",
          ps["z"] == [0, 3, 6] and ps["z_storey"] == [3, 6]
          and abs(ps["RDR"]["max"] - 0.02) < 1e-12)
    rows = profile_rows(a)
    check("profile: csv rows carry the storey elevation",
          ["1", "edp_story", "X", "IDR", "1", "6", "2", "0.03", "0.0232", "0.0368"]
          in rows, )
    check("profile: no profile, no rows", len(profile_rows(
        aggregate({"r": _rec(0.01)}, {"r": {"im": 1.0, "method": "code"}}))) == 1)

    print("-" * 56)
    print("{}/{} passed".format(total[0] - len(failed), total[0]))
    if failed:
        print("FAILURES: " + ", ".join(failed))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(_selftest())
