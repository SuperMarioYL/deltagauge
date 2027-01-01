"""Tests for the DeltaGauge measurement pipeline.

One section per build milestone: the canonical schema and its balance check
(m1), the gauge R&R error budget and the verdict it drives (m2), and the
importers, the report and the CLI that ties them together (m3). Everything runs
offline against the bundled demo data and fixtures built in-process -- no model
calls, no network and no external binaries.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import zipfile
from itertools import product
from pathlib import Path

import numpy as np
import pytest
from typer.testing import CliRunner

from deltagauge.cli import app
from deltagauge.gaugerr import (
    DECISION_QUANTILE,
    Delta,
    compare,
    compare_all,
    error_budget,
    model_scores,
)
from deltagauge.importers import csv as csv_runs
from deltagauge.importers import inspect as inspect_logs
from deltagauge.importers import promptfoo
from deltagauge.model import Observation, RunSet
from deltagauge.report import format_comparison, render_report

REPO_ROOT = Path(__file__).resolve().parents[1]
DEMO_CSV = REPO_ROOT / "examples" / "spark-open-vs-qwen3.8-flash-next.csv"

DEMO_MODEL_A = "spark-open"
DEMO_MODEL_B = "qwen3.8-flash-next"
DEMO_OBSERVATIONS = 1854
DEMO_DECISION_LIMIT = 1.4
DEMO_DELTA = -1.0


def _observation(
    model: str = "model-a",
    item: str = "item-001",
    judge: str = "judge-a",
    run: int = 1,
    score: float = 40.0,
    source: str = "csv",
) -> Observation:
    return Observation(model=model, item=item, judge=judge, run=run, score=score, source=source)


def _crossed(
    *,
    models: tuple[str, ...] = ("model-a", "model-b"),
    items: int = 2,
    judges: int = 2,
    runs: int = 2,
    score: float = 40.0,
) -> RunSet:
    """A complete, balanced design with every cell set to ``score``."""
    names = [f"item-{index:03d}" for index in range(1, items + 1)]
    gauges = [f"judge-{letter}" for letter in "abcd"[:judges]]
    observations = [
        _observation(model, item, judge, run, score)
        for model, item, judge, run in product(models, names, gauges, range(1, runs + 1))
    ]
    return RunSet(observations=tuple(observations))


def _variance_design(
    *,
    seed: int,
    parts: int = 60,
    judges: int = 3,
    runs: int = 3,
    sd_part: float = 10.0,
    sd_judge: float = 0.5,
    sd_error: float = 0.3,
    gap: float = 0.0,
) -> RunSet:
    """A random-effects design with known variance components.

    ``(model, item)`` is the part, every judge draws one effect it keeps for the
    whole study and every replicate adds independent error, so the injected
    standard deviations are exactly what the decomposition has to recover. The
    item effect is shared by both models, which keeps the model-to-model delta
    equal to ``gap`` instead of to a chance difference between two part samples.
    """
    rng = np.random.default_rng(seed)
    items = [f"item-{index:03d}" for index in range(1, parts + 1)]
    item_effect = dict(zip(items, rng.normal(0.0, sd_part, parts), strict=True))
    gauges = [f"judge-{letter}" for letter in "abcdef"[:judges]]
    judge_effect = rng.normal(0.0, sd_judge, judges)

    observations: list[Observation] = []
    for model in ("model-a", "model-b"):
        shift = -gap / 2 if model == "model-a" else gap / 2
        for item in items:
            for index, judge in enumerate(gauges):
                for run in range(1, runs + 1):
                    score = (
                        40.0
                        + shift
                        + item_effect[item]
                        + float(judge_effect[index])
                        + float(rng.normal(0.0, sd_error))
                    )
                    observations.append(_observation(model, item, judge, run, score))
    return RunSet(observations=tuple(observations))


def _promptfoo_export(models: tuple[str, ...], *, repeats: int = 3, judges: int = 2) -> dict:
    """A minimal promptfoo ``-o out.json`` export with one component per judge."""
    gauges = [f"judge-{letter}" for letter in "abc"[:judges]]
    results = []
    for model, item_index, repeat in product(models, range(1, 3), range(1, repeats + 1)):
        results.append(
            {
                "provider": {"id": model},
                "description": f"item-{item_index:03d}",
                "repeatIndex": repeat - 1,
                "gradingResult": {
                    "componentResults": [
                        {
                            "assertion": {"provider": judge},
                            "score": 39.0 + index + repeat / 10,
                        }
                        for index, judge in enumerate(gauges)
                    ]
                },
            }
        )
    return {"results": {"results": results}, "config": {}}


def _inspect_log(
    *,
    model: str = "spark-open",
    items: int = 2,
    epochs: int = 2,
    judges: int = 2,
    status: str = "success",
    header_error: object = None,
    sample_error: object = None,
) -> bytes:
    """An Inspect ``.eval`` archive: a header plus one sample per item and epoch."""
    gauges = [f"judge-{letter}" for letter in "abc"[:judges]]
    import io

    header: dict[str, object] = {"version": 2, "status": status, "eval": {"model": model}}
    if header_error is not None:
        header["error"] = header_error

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("header.json", json.dumps(header))
        sample_index = 0
        for item_index, epoch in product(range(1, items + 1), range(1, epochs + 1)):
            sample: dict[str, object] = {
                "id": f"item-{item_index:03d}",
                "epoch": epoch,
                "scores": {
                    judge: {"value": 39.0 + index + epoch / 10}
                    for index, judge in enumerate(gauges)
                },
            }
            if sample_error is not None and sample_index == 0:
                sample["error"] = sample_error
            archive.writestr(f"samples/item-{item_index:03d}_{epoch}.json", json.dumps(sample))
            sample_index += 1
    return buffer.getvalue()


def _inspect_json_log(
    *,
    model: str = "spark-open",
    items: int = 2,
    epochs: int = 2,
    judges: int = 2,
    status: str = "success",
    header_error: object = None,
    sample_error: object = None,
    score_shift: float = 0.0,
) -> dict:
    """The plain ``.json`` form ``inspect log convert`` writes for an Inspect log."""
    gauges = [f"judge-{letter}" for letter in "abc"[:judges]]
    document: dict[str, object] = {
        "version": 2,
        "status": status,
        "eval": {"model": model},
        "samples": [
            {
                "id": f"item-{item_index:03d}",
                "epoch": epoch,
                "scores": {
                    judge: {"value": 39.0 + index + epoch / 10 + score_shift}
                    for index, judge in enumerate(gauges)
                },
            }
            for item_index in range(1, items + 1)
            for epoch in range(1, epochs + 1)
        ],
    }
    if header_error is not None:
        document["error"] = header_error
    if sample_error is not None:
        document["samples"][0]["error"] = sample_error  # type: ignore[index]
    return document


def _write_csv(path: Path, run_set: RunSet) -> Path:
    """Write a run set in the canonical CSV format the CLI reads back."""
    rows = ["model,item,judge,run,score"]
    rows.extend(
        f"{observation.model},{observation.item},{observation.judge},"
        f"{observation.run},{observation.score!r}"
        for observation in run_set.observations
    )
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    return path


# --- m1: canonical schema and balance validation ----------------------------


def test_demo_file_loads_as_a_balanced_design() -> None:
    design = csv_runs.load(DEMO_CSV).design

    assert design.models == (DEMO_MODEL_B, DEMO_MODEL_A) or design.models == (
        DEMO_MODEL_A,
        DEMO_MODEL_B,
    )
    assert len(design.models) == 2
    assert len(design.items) == 103
    assert len(design.judges) == 3
    assert design.runs == (1, 2, 3)
    assert design.observations == DEMO_OBSERVATIONS


def test_every_cell_holds_exactly_one_score() -> None:
    run_set = _crossed(items=2, judges=2, runs=2)

    assert len(run_set.observations) == 2 * 2 * 2 * 2


def test_missing_cells_are_named() -> None:
    complete = _crossed(items=2, judges=2, runs=2)
    holed = tuple(
        observation
        for observation in complete.observations
        if not (observation.model == "model-a" and observation.judge == "judge-b")
    )

    with pytest.raises(ValueError) as failure:
        RunSet(observations=holed)

    message = str(failure.value)
    assert "not fully crossed" in message
    assert "model-a / item-001 / judge-b / run 1" in message


def test_duplicated_cells_are_rejected() -> None:
    duplicated = _crossed(items=2, judges=2, runs=2).observations + (_observation(score=41.0),)

    with pytest.raises(ValueError, match="duplicated cells"):
        RunSet(observations=duplicated)


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({"items": 1}, "at least 2 items"),
        ({"judges": 1}, "at least 2 judges"),
        ({"runs": 1}, "at least 2 runs"),
    ],
)
def test_a_dimension_too_small_to_decompose_is_rejected(kwargs: dict, expected: str) -> None:
    with pytest.raises(ValueError, match=expected):
        _crossed(**kwargs)


def test_an_empty_csv_reports_its_header_problem(tmp_path: Path) -> None:
    empty = tmp_path / "empty.csv"
    empty.write_text("", encoding="utf-8")

    with pytest.raises(ValueError, match="empty file"):
        csv_runs.load(empty)


def test_a_csv_missing_a_canonical_column_names_it(tmp_path: Path) -> None:
    partial = tmp_path / "partial.csv"
    partial.write_text("model,item,judge,run\nmodel-a,item-001,judge-a,1\n", encoding="utf-8")

    with pytest.raises(ValueError, match="missing required column\\(s\\) score"):
        csv_runs.load(partial)


def test_a_non_finite_score_is_refused_by_line_number(tmp_path: Path) -> None:
    broken = tmp_path / "broken.csv"
    broken.write_text(
        "model,item,judge,run,score\nmodel-a,item-001,judge-a,1,nan\n", encoding="utf-8"
    )

    with pytest.raises(ValueError) as failure:
        csv_runs.load(broken)

    assert "broken.csv:2" in str(failure.value)
    assert "finite" in str(failure.value)


# --- m2: the error budget, the decision limit and the verdict ---------------


def test_the_bundled_demo_reports_a_noise_verdict() -> None:
    run_set = csv_runs.load(DEMO_CSV)
    budget = error_budget(run_set)
    delta = compare(run_set, DEMO_MODEL_A, DEMO_MODEL_B)

    assert delta.delta == pytest.approx(DEMO_DELTA, abs=1e-6)
    assert budget.decision_limit == pytest.approx(DEMO_DECISION_LIMIT, abs=0.05)
    assert delta.verdict == "NOISE"


def test_repeatability_recovers_the_injected_run_to_run_error() -> None:
    budget = error_budget(_variance_design(seed=1, sd_error=0.3, sd_judge=0.0))

    assert budget.repeatability == pytest.approx(0.3, rel=0.15)


def test_judge_spread_is_attributed_to_reproducibility() -> None:
    none = error_budget(_variance_design(seed=1, sd_judge=0.0))
    spread = error_budget(_variance_design(seed=1, sd_judge=1.0))

    assert none.reproducibility < 0.1
    assert spread.reproducibility > 0.5


def test_part_to_part_is_signal_and_stays_out_of_grr() -> None:
    budget = error_budget(_variance_design(seed=1, sd_part=10.0))

    assert budget.part_to_part == pytest.approx(10.0, rel=0.2)
    assert budget.total_grr < budget.part_to_part / 10
    assert budget.pct_contribution < 5.0


def test_the_decision_limit_is_the_gauges_95_percent_measurement_limit() -> None:
    budget = error_budget(_variance_design(seed=2))

    assert budget.decision_limit == pytest.approx(DECISION_QUANTILE * budget.total_grr)


def test_the_verdict_flips_at_the_decision_limit() -> None:
    run_set = _variance_design(seed=3)
    limit = error_budget(run_set).decision_limit

    inside = compare(run_set, "model-a", "model-b")
    assert abs(inside.delta) < limit
    assert inside.verdict == "NOISE"

    pushed_set = _variance_design(seed=3, gap=4 * limit)
    pushed = compare(pushed_set, "model-a", "model-b")
    assert abs(pushed.delta) > error_budget(pushed_set).decision_limit
    assert pushed.verdict == "REAL"


def test_a_delta_is_judged_between_the_two_named_models() -> None:
    run_set = _variance_design(seed=4, gap=2.0)
    scores = model_scores(run_set)

    assert set(scores) == {"model-a", "model-b"}
    assert scores["model-b"] - scores["model-a"] == pytest.approx(2.0, abs=0.1)
    assert compare(run_set, "model-a", "model-b").delta == pytest.approx(-2.0, abs=0.1)
    assert compare(run_set, "model-b", "model-a").delta == pytest.approx(2.0, abs=0.1)
    assert compare_all(run_set)[0].verdict in {"REAL", "NOISE"}


def test_comparing_an_unknown_model_names_the_models_present() -> None:
    with pytest.raises(ValueError, match="no observations for model 'model-z'"):
        compare(_crossed(), "model-z", "model-a")


def test_a_zero_variance_design_has_a_zero_decision_limit() -> None:
    budget = error_budget(_crossed(score=40.0))

    assert budget.total_grr == 0.0
    assert budget.decision_limit == 0.0


# --- m3: importers, the report and the CLI ---------------------------------


def test_csv_ingest_round_trips_through_the_canonical_format(tmp_path: Path) -> None:
    runner = CliRunner()
    canonical = tmp_path / "runs.csv"

    result = runner.invoke(app, ["ingest", str(DEMO_CSV), "--from", "csv", "--out", str(canonical)])

    assert result.exit_code == 0, result.output
    assert "1,854 observations" in result.output
    reloaded = csv_runs.load(canonical)
    assert reloaded.design.observations == DEMO_OBSERVATIONS
    assert error_budget(reloaded).decision_limit == pytest.approx(
        error_budget(csv_runs.load(DEMO_CSV)).decision_limit
    )


def test_promptfoo_import_derives_the_judge_dimension(tmp_path: Path) -> None:
    export = tmp_path / "evals.json"
    export.write_text(json.dumps(_promptfoo_export(("spark-open",))), encoding="utf-8")

    run_set = promptfoo.load(export)
    design = run_set.design

    assert design.models == ("spark-open",)
    assert len(design.items) == 2
    assert len(design.judges) == 2
    assert design.runs == (1, 2, 3)
    assert {observation.source for observation in run_set.observations} == {"promptfoo"}


def test_promptfoo_export_without_repeats_asks_for_repeat(tmp_path: Path) -> None:
    export = tmp_path / "single.json"
    export.write_text(json.dumps(_promptfoo_export(("spark-open",), repeats=1)), encoding="utf-8")

    with pytest.raises(ValueError, match="--repeat"):
        promptfoo.load(export)


def test_promptfoo_export_graded_by_one_provider_asks_for_a_second_judge(
    tmp_path: Path,
) -> None:
    export = tmp_path / "single-judge.json"
    export.write_text(
        json.dumps(
            {
                "results": {
                    "results": [
                        {
                            "provider": {"id": "spark-open"},
                            "description": f"item-{index:03d}",
                            "repeatIndex": repeat - 1,
                            "score": 39.0,
                        }
                        for index in (1, 2)
                        for repeat in (1, 2)
                    ]
                },
                "config": {"defaultTest": {"options": {"provider": "judge-a"}}},
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="at least 2 judges"):
        promptfoo.load(export)


def test_promptfoo_import_rejects_a_foreign_json_document(tmp_path: Path) -> None:
    foreign = tmp_path / "notes.json"
    foreign.write_text(json.dumps({"hello": "world"}), encoding="utf-8")

    with pytest.raises(ValueError, match="no results array"):
        promptfoo.load(foreign)


def test_inspect_import_reads_a_zipped_eval_log(tmp_path: Path) -> None:
    log = tmp_path / "spark-open.eval"
    log.write_bytes(_inspect_log())

    run_set = inspect_logs.load(log)
    design = run_set.design

    assert design.models == ("spark-open",)
    assert len(design.items) == 2
    assert len(design.judges) == 2
    assert design.runs == (1, 2)
    assert {observation.source for observation in run_set.observations} == {"inspect"}


def test_inspect_log_with_one_epoch_asks_for_epochs(tmp_path: Path) -> None:
    log = tmp_path / "single-epoch.eval"
    log.write_bytes(_inspect_log(epochs=1))

    with pytest.raises(ValueError, match="--epochs"):
        inspect_logs.load(log)


def test_inspect_log_with_one_scorer_asks_for_a_second_judge(tmp_path: Path) -> None:
    log = tmp_path / "single-scorer.eval"
    log.write_bytes(_inspect_log(judges=1))

    with pytest.raises(ValueError, match="at least 2 scorers"):
        inspect_logs.load(log)


def test_report_quotes_the_demo_verdict_and_the_method() -> None:
    markdown = render_report(csv_runs.load(DEMO_CSV), data_source=DEMO_CSV.name)

    assert "| **Total GRR** |" in markdown
    assert "Decision limit: ±1.4" in markdown
    assert "| **NOISE** |" in markdown
    assert "crossed random-effects ANOVA" in markdown
    assert "Bootstrap and Bayesian estimators are out of scope" in markdown


def test_report_says_so_when_there_is_no_delta_to_judge() -> None:
    markdown = render_report(_crossed(models=("model-a",)), data_source="one-model.csv")

    assert "single model" in markdown
    assert "## Verdicts" in markdown


def test_cli_uses_the_bundled_dataset_when_no_path_is_given() -> None:
    result = CliRunner().invoke(app, ["describe"])

    assert result.exit_code == 0, result.output
    assert "1,854 observations, balanced" in result.output


def test_cli_describe_gauge_compare_and_report_run_end_to_end(tmp_path: Path) -> None:
    runner = CliRunner()

    described = runner.invoke(app, ["describe", str(DEMO_CSV)])
    assert described.exit_code == 0, described.output
    assert "2 models, 103 items, 3 judges, 3 runs = 1,854 observations, balanced" in (
        described.output
    )

    gauged = runner.invoke(app, ["gauge", str(DEMO_CSV)])
    assert gauged.exit_code == 0, gauged.output
    assert "Repeatability" in gauged.output
    assert "decision limit" in gauged.output
    assert "Total variation" in gauged.output
    assert "100.00%" in gauged.output

    judged = runner.invoke(app, ["compare", DEMO_MODEL_A, DEMO_MODEL_B, str(DEMO_CSV)])
    assert judged.exit_code == 0, judged.output
    assert "delta = -1.0" in judged.output
    assert "decision limit = ±1.4" in judged.output
    assert "NOISE" in judged.output

    target = tmp_path / "report.md"
    reported = runner.invoke(app, ["report", str(DEMO_CSV), "--out", str(target)])
    assert reported.exit_code == 0, reported.output
    assert "DeltaGauge error budget" in target.read_text(encoding="utf-8")


def test_cli_fails_loudly_on_an_unbalanced_design(tmp_path: Path) -> None:
    broken = tmp_path / "unbalanced.csv"
    rows = ["model,item,judge,run,score"]
    for model, item, judge, run in product(
        ("model-a", "model-b"), ("item-001", "item-002"), ("judge-a", "judge-b"), (1, 2)
    ):
        if (model, item, judge, run) == ("model-a", "item-002", "judge-b", 2):
            continue
        rows.append(f"{model},{item},{judge},{run},40.0")
    broken.write_text("\n".join(rows) + "\n", encoding="utf-8")

    result = CliRunner().invoke(app, ["describe", str(broken)])

    assert result.exit_code == 1
    assert "not fully crossed" in result.output


# --- v0.2: display escaping, log directories and the version lockstep -------


def test_compare_shows_a_model_name_verbatim_in_the_table(tmp_path: Path) -> None:
    csv_path = _write_csv(tmp_path / "markup.csv", _crossed(models=("x[/y]", "model-b")))

    result = CliRunner().invoke(app, ["compare", "x[/y]", "model-b", str(csv_path)])

    assert result.exit_code == 0, result.output
    assert "x[/y]" in result.output
    assert "NOISE" in result.output


def test_report_keeps_a_pipe_in_a_model_name_inside_its_cell() -> None:
    markdown = render_report(_crossed(models=("mod|el-a", "model-b")), data_source="pipe.csv")

    row = next(line for line in markdown.splitlines() if "el-a" in line)
    assert "mod\\|el-a" in row
    assert row.count("|") - row.count("\\|") == 8


def test_inspect_directory_merges_eval_and_converted_json_logs(tmp_path: Path) -> None:
    directory = tmp_path / "logs"
    directory.mkdir()
    (directory / "model-a.eval").write_bytes(_inspect_log(model="model-a"))
    converted = {
        "version": 2,
        "status": "success",
        "eval": {"model": "model-b"},
        "samples": [
            {
                "id": f"item-{item_index:03d}",
                "epoch": epoch,
                "scores": {"judge-a": {"value": 40.0}, "judge-b": {"value": 40.0}},
            }
            for item_index in (1, 2)
            for epoch in (1, 2)
        ],
    }
    (directory / "model-b.json").write_text(json.dumps(converted), encoding="utf-8")

    merged = inspect_logs.load(directory)

    assert merged.design.models == ("model-a", "model-b")
    assert len(merged.observations) == 16

    json_only = tmp_path / "json-only"
    json_only.mkdir()
    (json_only / "model-b.json").write_text(json.dumps(converted), encoding="utf-8")
    assert inspect_logs.load(json_only).design.models == ("model-b",)

    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(ValueError, match=r"no \.eval or \.json logs"):
        inspect_logs.load(empty)


def test_a_zero_variance_budget_does_not_claim_100_percent(tmp_path: Path) -> None:
    csv_path = _write_csv(tmp_path / "flat.csv", _crossed(score=40.0))

    gauged = CliRunner().invoke(app, ["gauge", str(csv_path)])

    assert gauged.exit_code == 0, gauged.output
    assert "100.00%" not in gauged.output
    assert "—" in gauged.output

    markdown = render_report(csv_runs.load(csv_path), data_source="flat.csv")

    assert "100.00%" not in markdown
    assert "—" in markdown


def test_every_version_surface_names_the_same_release() -> None:
    version = (REPO_ROOT / "VERSION").read_text(encoding="utf-8").strip()

    for readme in ("README.md", "README.en.md"):
        badge = (REPO_ROOT / readme).read_text(encoding="utf-8")
        assert f"badge/version-{version}-" in badge, readme

    site = json.loads((REPO_ROOT / "web" / "site.json").read_text(encoding="utf-8"))
    assert site["meta"]["implementation_version"] == version

    headings = [
        line
        for line in (REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8").splitlines()
        if line.startswith("## ")
    ]
    assert headings[0] == f"## {version}"


# --- v0.3: verdict rendering, failed logs and report escaping ----------------


def _gfm_cells(row: str) -> list[str]:
    """Split a GFM table row into cells; a backslash escapes the next character."""
    cells: list[str] = []
    current: list[str] = []
    index = 0
    while index < len(row):
        char = row[index]
        if char == "\\" and index + 1 < len(row):
            current.append(row[index + 1])
            index += 2
            continue
        if char == "|":
            cells.append("".join(current).strip())
            current = []
        else:
            current.append(char)
        index += 1
    cells.append("".join(current).strip())
    return cells[1:-1]


def test_verdict_values_keep_the_printed_inequality_consistent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import deltagauge.cli as cli_module
    import deltagauge.report as report_module

    fixture = _write_csv(tmp_path / "fixture.csv", _crossed())
    runner = CliRunner()
    colliding = [
        (-1.04, 1.0256, "REAL"),
        (1.04, 1.030147, "REAL"),
        (5.6125, 5.607989, "REAL"),
        (0.9999, 0.9998, "REAL"),
    ]
    for delta, limit, verdict in colliding:
        delta_text, limit_text = format_comparison(delta, limit, verdict)
        assert abs(float(delta_text)) > float(limit_text), (delta, limit, delta_text, limit_text)

        comparison = Delta(
            model_a="model-a",
            model_b="model-b",
            score_a=40.0,
            score_b=40.0 - delta,
            delta=delta,
            decision_limit=limit,
            verdict=verdict,
        )
        monkeypatch.setattr(report_module, "compare_all", lambda _run_set, c=comparison: (c,))
        markdown = report_module.render_report(_crossed(), data_source="fixture.csv")
        row = next(line for line in markdown.splitlines() if "**REAL**" in line)
        cells = _gfm_cells(row)
        assert len(cells) == 7
        assert abs(float(cells[4].lstrip("+"))) > float(cells[5].lstrip("±"))

        monkeypatch.setattr(cli_module, "compare_models", lambda *_args, c=comparison: c)
        compared = runner.invoke(app, ["compare", "model-a", "model-b", str(fixture)])
        assert compared.exit_code == 0, compared.output
        line = next(row for row in compared.output.splitlines() if row.startswith("delta = "))
        printed = line.split()
        assert printed[2] == delta_text
        assert printed[6] == f"±{limit_text}"
        assert abs(float(printed[2])) > float(printed[6].lstrip("±"))
        assert "REAL" in line

    assert format_comparison(-1.1, 1.0, "REAL") == ("-1.1", "1.0")
    assert format_comparison(0.8, 1.0, "NOISE") == ("0.800", "1.0")
    assert format_comparison(1.2, 1.0, "REAL") == ("1.2", "1.0")
    assert format_comparison(4.6, 5.6, "NOISE") == ("4.6", "5.6")


def test_output_path_cannot_overwrite_the_input_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = CliRunner()
    runs = _write_csv(tmp_path / "runs.csv", _crossed())
    rows = runs.read_text(encoding="utf-8").splitlines()
    rows[0] += ",note"
    runs.write_text("\n".join(f"{row},keep" for row in rows) + "\n", encoding="utf-8")
    original = runs.read_bytes()

    collided = runner.invoke(app, ["report", str(runs), "--out", str(runs)])
    assert collided.exit_code == 1
    flat = "".join(collided.output.split())
    assert "refusingtooverwritetheinput" in flat
    assert str(runs) in flat
    assert runs.read_bytes() == original
    assert runner.invoke(app, ["gauge", str(runs)]).exit_code == 0

    symlink = tmp_path / "symlink.csv"
    symlink.symlink_to(runs)
    linked = runner.invoke(app, ["report", str(runs), "--out", str(symlink)])
    assert linked.exit_code == 1
    assert runs.read_bytes() == original

    hardlink = tmp_path / "hardlink.csv"
    os.link(runs, hardlink)
    linked = runner.invoke(app, ["report", str(runs), "--out", str(hardlink)])
    assert linked.exit_code == 1
    assert runs.read_bytes() == original

    demo_before = DEMO_CSV.read_bytes()
    demo = runner.invoke(app, ["report", "--out", str(DEMO_CSV)])
    assert demo.exit_code == 1
    assert DEMO_CSV.read_bytes() == demo_before

    export = tmp_path / "evals.json"
    export.write_text(json.dumps(_promptfoo_export(("model-a", "model-b"))), encoding="utf-8")
    export_before = export.read_bytes()
    ingested = runner.invoke(
        app, ["ingest", str(export), "--from", "promptfoo", "--out", str(export)]
    )
    assert ingested.exit_code == 1
    assert export.read_bytes() == export_before
    assert json.loads(export.read_text(encoding="utf-8"))

    default_dir = tmp_path / "default_out"
    default_dir.mkdir()
    default_runs = default_dir / "runs.csv"
    default_runs.write_bytes(original)
    monkeypatch.chdir(default_dir)
    defaulted = runner.invoke(app, ["ingest", "runs.csv"])
    assert defaulted.exit_code == 1
    assert default_runs.read_bytes() == original
    assert ",keep" in default_runs.read_text(encoding="utf-8")

    control_csv = _write_csv(tmp_path / "ctl.csv", _crossed())
    control_bytes = control_csv.read_bytes()
    report_path = tmp_path / "report.md"
    reported = runner.invoke(app, ["report", str(control_csv), "--out", str(report_path)])
    assert reported.exit_code == 0, reported.output
    assert "DeltaGauge error budget" in report_path.read_text(encoding="utf-8")
    assert control_csv.read_bytes() == control_bytes

    control_export = tmp_path / "evals_ctl.json"
    control_export.write_text(
        json.dumps(_promptfoo_export(("model-a", "model-b"))), encoding="utf-8"
    )
    control_export_bytes = control_export.read_bytes()
    control_out = tmp_path / "out_ctl.csv"
    control_ingest = runner.invoke(
        app,
        ["ingest", str(control_export), "--from", "promptfoo", "--out", str(control_out)],
    )
    assert control_ingest.exit_code == 0, control_ingest.output
    assert control_out.read_text(encoding="utf-8").startswith("model,item,judge,run,score")
    assert control_export.read_bytes() == control_export_bytes


def _run_with_file_limit(arguments: list[str]) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONPATH"] = os.pathsep.join(
        part for part in (str(REPO_ROOT / "src"), env.get("PYTHONPATH")) if part
    )
    command = shlex.join([sys.executable, "-m", "deltagauge.cli", *arguments])
    return subprocess.run(
        ["bash", "-c", f"ulimit -f 1; exec {command}"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_failed_output_write_preserves_the_previous_artifact(tmp_path: Path) -> None:
    runner = CliRunner()
    runs = tmp_path / "runs.csv"
    _write_csv(runs, _crossed())

    replaced = runner.invoke(app, ["ingest", str(DEMO_CSV), "--from", "csv", "--out", str(runs)])
    assert replaced.exit_code == 0, replaced.output
    complete = runs.read_bytes()
    assert complete.startswith(b"model,item,judge,run,score")
    assert len(complete.splitlines()) == 1855
    assert sorted(path.name for path in tmp_path.iterdir()) == ["runs.csv"]

    failed = _run_with_file_limit(["ingest", str(DEMO_CSV), "--from", "csv", "--out", str(runs)])
    assert failed.returncode != 0
    assert runs.read_bytes() == complete
    assert sorted(path.name for path in tmp_path.iterdir()) == ["runs.csv"]
    assert runner.invoke(app, ["gauge", str(runs)]).exit_code == 0

    report_path = tmp_path / "report.md"
    reported = runner.invoke(app, ["report", str(runs), "--out", str(report_path)])
    assert reported.exit_code == 0, reported.output
    previous_report = report_path.read_bytes()
    assert b"DeltaGauge error budget" in previous_report
    assert sorted(path.name for path in tmp_path.iterdir()) == ["report.md", "runs.csv"]

    failed_report = _run_with_file_limit(["report", str(runs), "--out", str(report_path)])
    assert failed_report.returncode != 0
    assert report_path.read_bytes() == previous_report
    assert sorted(path.name for path in tmp_path.iterdir()) == ["report.md", "runs.csv"]

    absent = tmp_path / "absent.csv"
    failed_absent = _run_with_file_limit(
        ["ingest", str(DEMO_CSV), "--from", "csv", "--out", str(absent)]
    )
    assert failed_absent.returncode != 0
    assert not absent.exists()
    assert sorted(path.name for path in tmp_path.iterdir()) == ["report.md", "runs.csv"]


def test_report_escapes_backslashes_before_pipes() -> None:
    for name in (r"mod\|el-a", "mod|el-a", "mod\npipe"):
        markdown = render_report(_crossed(models=(name, "model-b")), data_source="escape.csv")
        row = next(line for line in markdown.splitlines() if "model-b" in line and "NOISE" in line)
        cells = _gfm_cells(row)
        assert len(cells) == 7, row
        assert {cells[0], cells[1]} == {name.replace("\n", " ").replace("\r", " "), "model-b"}
        assert cells[6] == "**NOISE**"


def test_inspect_directory_does_not_double_read_converted_log(tmp_path: Path) -> None:
    runner = CliRunner()
    paired = tmp_path / "paired"
    paired.mkdir()
    eval_bytes = _inspect_log(model="model-a")
    (paired / "model-a.eval").write_bytes(eval_bytes)
    (paired / "model-a.json").write_text(
        json.dumps(_inspect_json_log(model="model-a")), encoding="utf-8"
    )

    single = tmp_path / "single"
    single.mkdir()
    (single / "model-a.eval").write_bytes(eval_bytes)
    eval_csv = tmp_path / "eval.csv"
    pair_csv = tmp_path / "pair.csv"
    assert (
        runner.invoke(
            app, ["ingest", str(single), "--from", "inspect", "--out", str(eval_csv)]
        ).exit_code
        == 0
    )
    result = runner.invoke(
        app, ["ingest", str(paired), "--from", "inspect", "--out", str(pair_csv)]
    )
    assert result.exit_code == 0, result.output
    assert pair_csv.read_bytes() == eval_csv.read_bytes()

    loaded = inspect_logs.load(paired)
    assert loaded.design.models == ("model-a",)
    assert len(loaded.observations) == 8

    json_only = tmp_path / "json-only"
    json_only.mkdir()
    (json_only / "model-a.json").write_text(
        json.dumps(_inspect_json_log(model="model-a")), encoding="utf-8"
    )
    assert len(inspect_logs.load(json_only).observations) == 8

    merged = tmp_path / "merged"
    merged.mkdir()
    (merged / "model-a.eval").write_bytes(eval_bytes)
    (merged / "model-b.json").write_text(
        json.dumps(_inspect_json_log(model="model-b")), encoding="utf-8"
    )
    merged_set = inspect_logs.load(merged)
    assert merged_set.design.models == ("model-a", "model-b")
    assert len(merged_set.observations) == 16

    conflicting = tmp_path / "conflicting"
    conflicting.mkdir()
    (conflicting / "model-a.eval").write_bytes(eval_bytes)
    (conflicting / "model-a.json").write_text(
        json.dumps(_inspect_json_log(model="model-a", score_shift=1.0)), encoding="utf-8"
    )
    with pytest.raises(ValueError) as failure:
        inspect_logs.load(conflicting)
    message = str(failure.value)
    assert "model-a.eval" in message and "model-a.json" in message
    no_csv = tmp_path / "conflicting.csv"
    failed = runner.invoke(
        app, ["ingest", str(conflicting), "--from", "inspect", "--out", str(no_csv)]
    )
    assert failed.exit_code != 0
    assert not no_csv.exists()

    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(ValueError, match=r"no \.eval or \.json logs"):
        inspect_logs.load(empty)


def test_inspect_failed_or_incomplete_logs_are_rejected(tmp_path: Path) -> None:
    runner = CliRunner()
    cases = [
        ("failed.eval", _inspect_log(status="error", header_error={"message": "boom"}), "error"),
        ("cancelled.eval", _inspect_log(status="cancelled"), "cancelled"),
        ("started.eval", _inspect_log(status="started"), "started"),
        (
            "failed.json",
            json.dumps(
                _inspect_json_log(status="error", header_error={"message": "boom"})
            ).encode(),
            "error",
        ),
    ]
    for filename, payload, status_text in cases:
        log = tmp_path / filename
        log.write_bytes(payload)
        with pytest.raises(ValueError) as failure:
            inspect_logs.load(log)
        message = str(failure.value)
        assert filename in message
        assert status_text in message
        out = tmp_path / f"{filename}.csv"
        result = runner.invoke(app, ["ingest", str(log), "--from", "inspect", "--out", str(out)])
        assert result.exit_code != 0
        assert not out.exists()

    control = tmp_path / "success.eval"
    control.write_bytes(_inspect_log())
    assert len(inspect_logs.load(control).observations) == 8

    header_error = tmp_path / "header-error.eval"
    header_error.write_bytes(_inspect_log(header_error="boom"))
    with pytest.raises(ValueError, match="header carries error"):
        inspect_logs.load(header_error)

    sample_error = tmp_path / "sample-error.eval"
    sample_error.write_bytes(_inspect_log(sample_error={"message": "scorer crashed"}))
    with pytest.raises(ValueError, match=r"sample 0 carries error"):
        inspect_logs.load(sample_error)

    mixed = tmp_path / "mixed"
    mixed.mkdir()
    (mixed / "good.eval").write_bytes(_inspect_log(model="model-a"))
    (mixed / "bad.eval").write_bytes(
        _inspect_log(model="model-b", status="error", header_error="boom")
    )
    with pytest.raises(ValueError) as failure:
        inspect_logs.load(mixed)
    assert "bad.eval" in str(failure.value)


def test_promptfoo_failed_rows_are_refused_not_imported_as_zero(tmp_path: Path) -> None:
    runner = CliRunner()
    failed = _promptfoo_export(("model-good", "model-broken"), repeats=2)
    for row in failed["results"]["results"]:
        if row["provider"]["id"] == "model-broken":
            row["success"] = False
            row["failureReason"] = 1
            row["error"] = "Provider error: request timed out"
            for component in row["gradingResult"]["componentResults"]:
                component["pass"] = False
    failed_path = tmp_path / "failed.json"
    failed_path.write_text(json.dumps(failed), encoding="utf-8")

    out = tmp_path / "runs.csv"
    result = runner.invoke(
        app, ["ingest", str(failed_path), "--from", "promptfoo", "--out", str(out)]
    )
    assert result.exit_code == 1
    assert "results[" in result.output
    assert "timed out" in result.output
    assert not out.exists()
    with pytest.raises(ValueError, match="failed execution"):
        promptfoo.load(failed_path)

    control = _promptfoo_export(("model-good", "model-broken"), repeats=2)
    for row in control["results"]["results"]:
        row["success"] = True
        for component in row["gradingResult"]["componentResults"]:
            component["pass"] = True
    control_path = tmp_path / "control.json"
    control_path.write_text(json.dumps(control), encoding="utf-8")
    loaded = promptfoo.load(control_path)
    assert len(loaded.observations) == 16
    assert loaded.design.observations == 16

    only_good = _promptfoo_export(("model-good", "model-broken"), repeats=2)
    keep = [row for row in only_good["results"]["results"] if row["provider"]["id"] == "model-good"]
    good_path = tmp_path / "good.json"
    good_path.write_text(json.dumps({"results": {"results": keep}, "config": {}}), encoding="utf-8")
    good = promptfoo.load(good_path)
    assert good.design.models == ("model-good",)
    assert len(good.observations) == 8
    with pytest.raises(ValueError, match="no observations for model 'model-broken'"):
        compare(good, "model-good", "model-broken")

    zeros = _promptfoo_export(("model-good",), repeats=2)
    for row in zeros["results"]["results"]:
        for component in row["gradingResult"]["componentResults"]:
            component["score"] = 0.0
    zeros_path = tmp_path / "zeros.json"
    zeros_path.write_text(json.dumps(zeros), encoding="utf-8")
    zero_set = promptfoo.load(zeros_path)
    assert len(zero_set.observations) == 8
    assert {observation.score for observation in zero_set.observations} == {0.0}

    component_error = _promptfoo_export(("model-good",), repeats=2)
    component_error["results"]["results"][0]["gradingResult"]["componentResults"][0]["error"] = (
        "judge crashed"
    )
    error_path = tmp_path / "component-error.json"
    error_path.write_text(json.dumps(component_error), encoding="utf-8")
    with pytest.raises(ValueError, match=r"componentResults\[0\]\.error"):
        promptfoo.load(error_path)

    component_pass = _promptfoo_export(("model-good",), repeats=2)
    component_pass["results"]["results"][0]["gradingResult"]["componentResults"][0]["pass"] = False
    pass_path = tmp_path / "component-pass.json"
    pass_path.write_text(json.dumps(component_pass), encoding="utf-8")
    with pytest.raises(ValueError, match=r"componentResults\[0\]\.pass=false"):
        promptfoo.load(pass_path)
