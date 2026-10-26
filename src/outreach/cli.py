"""Operator CLI. Config is loaded inside commands, so `outreach --help` needs no config or env."""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, NoReturn

import typer

from outreach.actions.brief import BriefAndPlan
from outreach.actions.draft import Drafter
from outreach.actions.email_waterfall import EmailWaterfall
from outreach.actions.gate import Gate
from outreach.actions.intake import Intake, ManualIntake
from outreach.actions.pipeline import Pipeline
from outreach.actions.research import Research
from outreach.actions.send import Sender
from outreach.actions.track import Tracker
from outreach.adapters.email import Verifier
from outreach.adapters.store import Store
from outreach.config import AppConfig, EnvSettings, load_config
from outreach.domain.enums import Confidence, EmailStatus, GateResult, Stage, SuppressionReason
from outreach.domain.models import (
    Draft,
    Suppression,
    identity_hashes,
    matches_suppression,
    suppression_for,
)
from outreach.domain.text import word_count
from outreach.errors import ConfigError, NotFoundError, OutreachError
from outreach.guardrails import find_placeholders
from outreach.log import setup_logging
from outreach.sandbox.cleanup import CleanupReport, run_cleanup
from outreach.sandbox.ledger import SandboxLedger
from outreach.sandbox.policy import banner, sandbox_ledger_on, sandbox_target
from outreach.services import factory

app = typer.Typer(
    name="outreach",
    help="YC founder-outreach pipeline. One operator approves every send.",
    no_args_is_help=True,
    add_completion=False,
)

ConfigDirOpt = Annotated[
    Path | None,
    typer.Option("--config-dir", help="Directory with settings.yaml and guardrails.yaml."),
]


def _fail(message: str, code: int) -> NoReturn:
    print(message, file=sys.stderr)
    raise typer.Exit(code)


def _load(config_dir: Path | None) -> tuple[AppConfig, EnvSettings]:
    setup_logging()
    try:
        env = EnvSettings()
        cfg = load_config(config_dir or env.OUTREACH_CONFIG_DIR)
        target = sandbox_target(env)
    except ConfigError as exc:
        _fail(f"config error: {exc}", 2)
    except ValueError as exc:  # pydantic-settings env validation
        _fail(f"config error: invalid environment: {exc}", 2)
    if target is not None:
        print(
            banner(target, ledger=sandbox_ledger_on(env)), file=sys.stderr
        )  # stderr: stdout stays parseable
    return cfg, env


def get_store(cfg: AppConfig, env: EnvSettings) -> Store:
    """Seam for tests."""
    return factory.build_store(cfg, env)


@app.command("check-config")
def check_config(config_dir: ConfigDirOpt = None) -> None:
    """Validate config/*.yaml and print warnings."""
    cfg, env = _load(config_dir)
    for w in [*cfg.warnings, *factory.jev_warnings(cfg, env)]:
        print(f"warning: {w}")
    print("config ok")


def get_pipeline(cfg: AppConfig, env: EnvSettings) -> tuple[Pipeline, list[str]]:
    """Seam for tests. Missing optional keys skip a stage with a warning. One store is built
    and shared by every stage (a memory store would otherwise be a new, empty one each)."""
    store = get_store(cfg, env)
    warnings: list[str] = []
    research, research_warn = get_research(cfg, env, store=store)
    warnings += research_warn
    try:
        emails, email_warn = get_waterfall(cfg, env, store=store)
        warnings += email_warn
    except ConfigError as exc:
        emails = None
        warnings.append(f"emails stage off: {exc}")
    try:
        llm = factory.build_llm(cfg, env)
    except ConfigError as exc:
        llm = None
        warnings.append(f"brief/draft/gate off: {exc}")
    brief = BriefAndPlan(store, llm) if llm else None
    drafter = Drafter(store, llm, cfg.settings.copy_, cfg.playbook) if llm else None
    gate = Gate(store, llm, cfg.settings.copy_, cfg.playbook, judge=factory.build_judge(cfg, env),
                jev_threshold=cfg.settings.jev.gate_threshold) if llm else None  # fmt: skip
    intake = Intake(store, factory.build_directory(cfg), factory.build_page_reader(cfg), llm)
    return Pipeline(store, intake, research, emails, brief, drafter, gate), warnings


@app.command()
def run(
    input: Annotated[
        Path | None, typer.Option("--input", help="Optional file with YC company URLs.")
    ] = None,
    draft: Annotated[
        bool, typer.Option("--draft", help="Also draft + gate companies that are ready.")
    ] = False,
    no_pasted: Annotated[
        bool, typer.Option("--no-pasted", help="Ignore URLs pasted into Airtable companies.")
    ] = False,
    config_dir: ConfigDirOpt = None,
) -> None:
    """Every stage in order: intake (file + Airtable rows) > research > emails > brief.
    Nothing is sent; sending stays `outreach send --approved`."""
    if input is not None and not input.is_file():
        _fail(f"file not found: {input}", 2)
    cfg, env = _load(config_dir)
    lines = input.read_text(encoding="utf-8").splitlines() if input else []
    try:
        pipeline, warnings = get_pipeline(cfg, env)
        result = pipeline.run(lines, pasted=not no_pasted, draft=draft)
    except OutreachError as exc:
        _fail(f"run failed: {type(exc).__name__}: {exc}", 1)
    for w in warnings:
        print(f"warning: {w}")
    i = result.intake
    print(f"intake:   {len(i.created)} new, {len(i.duplicates)} duplicate, "
          f"{len(i.invalid) + len(i.not_found) + len(i.unresolved)} skipped, "
          f"{len(i.errors)} errors")  # fmt: skip
    for item in i.duplicates + i.invalid + i.not_found + i.unresolved + i.errors:
        print(f"          {item}")
    for stage, c in result.stages.items():
        label = f"{stage}:"
        print(f"{label:<9} {c['ok']} done, {c['skipped']} already done, {c['failed']} failed")
    for s in result.skipped_stages:
        print(f"skipped:  {s}")
    for f in result.failures:
        print(f"failed:   {f}")
    if draft:
        print("next: review drafts, tick approved, then `outreach send --approved --dry-run`")
    else:
        print("next: `outreach run --draft` once config/playbook.yaml has offers")


def get_intake(cfg: AppConfig, env: EnvSettings, *, with_llm: bool) -> Intake:
    """Seam for tests."""
    llm = factory.build_llm(cfg, env) if with_llm else None
    return Intake(
        get_store(cfg, env), factory.build_directory(cfg), factory.build_page_reader(cfg), llm
    )


@app.command()
def intake(
    input: Annotated[
        Path | None, typer.Option("--input", help="File with YC company URLs, one per line.")
    ] = None,
    image: Annotated[
        Path | None, typer.Option("--image", help="Screenshot (png/jpg/webp) listing companies.")
    ] = None,
    config_dir: ConfigDirOpt = None,
) -> None:
    """Stage intake: create one company record per YC company (duplicates skipped)."""
    if input is None and image is None:
        _fail("pass --input and/or --image", 2)
    for path in (input, image):
        if path is not None and not path.is_file():
            _fail(f"file not found: {path}", 2)
    cfg, env = _load(config_dir)
    lines = input.read_text(encoding="utf-8").splitlines() if input else []
    try:
        intake_report = get_intake(cfg, env, with_llm=image is not None).run(lines, image)
    except (OutreachError, ValueError) as exc:
        _fail(f"intake failed: {type(exc).__name__}: {exc}", 1)
    for c in intake_report.created:
        print(f"{'created':<10} {c.id}  {c.name}  {c.yc_url}")
    for label, items in (
        ("duplicate", intake_report.duplicates), ("invalid", intake_report.invalid),
        ("not_found", intake_report.not_found), ("unresolved", intake_report.unresolved),
        ("error", intake_report.errors),
    ):  # fmt: skip
        for item in items:
            print(f"{label:<10} {item}")
    r = intake_report
    print(
        f"intake: {len(r.created)} created, {len(r.duplicates)} duplicate, "
        f"{len(r.invalid) + len(r.not_found) + len(r.unresolved)} skipped, "
        f"{len(r.errors)} errors"
    )
    if not intake_report.ok:
        raise typer.Exit(1)


@app.command("intake-manual")
def intake_manual(
    company: Annotated[str, typer.Option("--company", help="Company name.")],
    website: Annotated[str, typer.Option("--website", help="Company website, https://...")],
    name: Annotated[str, typer.Option("--name", help="Founder name.")],
    role: Annotated[str, typer.Option("--role", help="Founder title, e.g. Founder/CEO.")],
    email: Annotated[str, typer.Option("--email", help="The founder's email address.")],
    config_dir: ConfigDirOpt = None,
) -> None:
    """Stage intake for a company with no YC page (your own, a test company).

    Research then reads its website only. Run it again with another --name to add a second
    founder to the same company. The address is yours to vouch for; `send` still re-verifies it."""
    cfg, env = _load(config_dir)
    try:
        report = ManualIntake(get_store(cfg, env)).add(
            company=company, website=website, name=name, role=role, email=email
        )
    except ValueError as exc:
        _fail(f"intake-manual: {exc}", 2)
    except OutreachError as exc:
        _fail(f"intake-manual failed: {type(exc).__name__}: {exc}", 1)
    if report.suppressed:
        print(f"{'suppressed':<10} this address is on the never-contact list; nothing added")
        raise typer.Exit(1)
    if report.too_late:
        print(f"{'too late':<10} {report.company.id if report.company else '-'}  this company is "
              "already planned, so a new founder would never be contacted; add founders before "
              "the plan stage")  # fmt: skip
        raise typer.Exit(1)
    if report.duplicate_founder:
        print(f"{'duplicate':<10} {report.company.id if report.company else '-'}  "
              "this founder is already on the company")  # fmt: skip
        raise typer.Exit(0)
    if report.company is None or report.founder is None:  # not reachable: add() sets both
        _fail("intake-manual: nothing was added", 1)
    label = "created" if report.created_company else "added"
    print(f"{label:<10} {report.company.id}  {report.company.name}  founder {report.founder.id}")
    print("next: `outreach research --company-id <id>` or `outreach run`")


def get_research(
    cfg: AppConfig, env: EnvSettings, *, store: Store | None = None
) -> tuple[Research, list[str]]:
    """Seam for tests. Website facts are optional: missing keys only skip them."""
    warnings: list[str] = []
    researcher = llm = None
    try:
        researcher = factory.build_researcher(cfg, env)
        llm = factory.build_llm(cfg, env)
    except ConfigError as exc:
        warnings.append(f"website facts disabled: {exc}")
        researcher = llm = None
    research = Research(
        store if store is not None else get_store(cfg, env),
        factory.build_directory(cfg),
        factory.build_page_reader(cfg),
        researcher,
        llm,
    )
    return research, warnings


@app.command()
def research(
    company_id: Annotated[
        list[str] | None,
        typer.Option("--company-id", help="Only these company record ids (repeatable)."),
    ] = None,
    config_dir: ConfigDirOpt = None,
) -> None:
    """Stage research: founders from the YC page + up to 8 sourced facts per company."""
    cfg, env = _load(config_dir)
    try:
        runner, warnings = get_research(cfg, env)
    except OutreachError as exc:
        _fail(f"research failed: {type(exc).__name__}: {exc}", 1)
    for w in warnings:
        print(f"warning: {w}")
    results = runner.run(company_id or None)
    if not results:
        print("research: nothing to do (no companies at stage intake)")
        return
    failed = 0
    for cid, res in results.items():
        if not res.ok:
            failed += 1
            print(f"{'failed':<10} {cid}  {res.error}")
        elif res.data.get("skipped"):
            print(f"{'skipped':<10} {cid}  already researched")
        else:
            d = res.data
            notes = "; ".join(d.get("notes") or [])
            print(
                f"{'done':<10} {cid}  founders +{d['founders_created']} "
                f"(existing {d['founders_existing']}, suppressed {d['founders_suppressed']})"
                f"  facts {d['facts']}" + (f"  [{notes}]" if notes else "")
            )
    print(f"research: {len(results) - failed} ok, {failed} failed")
    if failed:
        raise typer.Exit(1)


def get_waterfall(
    cfg: AppConfig, env: EnvSettings, *, store: Store | None = None
) -> tuple[EmailWaterfall, list[str]]:
    """Seam for tests."""
    verifier, warnings = factory.build_verifier(cfg, env)
    try:
        researcher = factory.build_researcher(cfg, env)
    except ConfigError as exc:
        warnings.append(f"published-email search disabled: {exc}")
        researcher = None
    fetchers, searchers, source_warnings = factory.build_email_sources(cfg, env)
    finders, finder_warnings = factory.build_finders(cfg, env)
    guess_verifier = factory.build_guess_verifier(cfg, env)
    warnings.extend(source_warnings + finder_warnings)
    if guess_verifier is None:
        warnings.append("MV_WEBHOOK_URL not set: pattern guessing off")
    waterfall = EmailWaterfall(
        store if store is not None else get_store(cfg, env), verifier, researcher, finders,
        fallback_fetchers=fetchers, searchers=searchers,
        guess=guess_verifier is not None, guess_verifier=guess_verifier,
    )  # fmt: skip
    return waterfall, warnings


@app.command()
def emails(
    company_id: Annotated[
        list[str] | None,
        typer.Option("--company-id", help="Only founders of these companies (repeatable)."),
    ] = None,
    config_dir: ConfigDirOpt = None,
) -> None:
    """Stages email_find + verify: find and score each founder's email (never guesses)."""
    cfg, env = _load(config_dir)
    try:
        waterfall, warnings = get_waterfall(cfg, env)
    except OutreachError as exc:
        _fail(f"emails failed: {type(exc).__name__}: {exc}", 1)
    for w in warnings:
        print(f"warning: {w}")
    results = waterfall.run(company_id or None)
    if not results:
        print("emails: nothing to do (no founders waiting for the email lookup)")
        return
    failed = 0
    for fid, res in results.items():
        if not res.ok:
            failed += 1
            print(f"{'failed':<10} {fid}  {res.error}")
        elif res.data.get("skipped"):
            print(f"{'skipped':<10} {fid}  already verified")
        else:
            tried = ", ".join(res.data.get("tried") or []) or "-"
            url = res.data.get("evidence_url")
            print(
                f"{'done':<10} {fid}  {res.data['result']}  (tried: {tried})"
                + (f"  <{url}>" if url else "")
            )
    notes = sorted({n for r in results.values() for n in (r.data.get("notes") or [])})
    for n in notes:
        print(f"note: {n}")
    print(f"emails: {len(results) - failed} ok, {failed} failed")
    if failed:
        raise typer.Exit(1)


def get_brief(cfg: AppConfig, env: EnvSettings) -> BriefAndPlan:
    """Seam for tests."""
    return BriefAndPlan(get_store(cfg, env), factory.build_llm(cfg, env))


@app.command()
def brief(
    company_id: Annotated[
        list[str] | None,
        typer.Option("--company-id", help="Only these company record ids (repeatable)."),
    ] = None,
    config_dir: ConfigDirOpt = None,
) -> None:
    """Stages brief + plan: summary, 5-line brief (facts only) and founder pitch order."""
    cfg, env = _load(config_dir)
    try:
        runner = get_brief(cfg, env)
    except OutreachError as exc:
        _fail(f"brief failed: {type(exc).__name__}: {exc}", 1)
    results = runner.run(company_id or None)
    if not results:
        print("brief: nothing to do (no researched companies waiting for brief or plan)")
        return
    failed = 0
    for cid, steps in results.items():
        bad = next((s for s in steps if not s.ok), None)
        if bad is not None:
            failed += 1
            print(f"{'failed':<10} {cid}  {bad.error}")
            continue
        b = steps[0].data
        if b.get("skipped"):
            print(f"{'skipped':<10} {cid}  already briefed")
            continue
        unknown = ", ".join(b.get("unknown") or []) or "-"
        order = "; ".join(steps[1].data.get("order") or []) if len(steps) > 1 else ""
        print(f"{'done':<10} {cid}  {b['summary']}")
        print(f"{'':<10} unknown lines: {unknown} | pitch: {order}")
    print(f"brief: {len(results) - failed} ok, {failed} failed")
    if failed:
        raise typer.Exit(1)


def get_drafter(cfg: AppConfig, env: EnvSettings) -> Drafter:
    """Seam for tests."""
    return Drafter(
        get_store(cfg, env), factory.build_llm(cfg, env), cfg.settings.copy_, cfg.playbook
    )


@app.command()
def draft(
    company_id: Annotated[
        list[str],
        typer.Option("--company-id", help="Company record id(s) to draft for (required)."),
    ],
    redraft: Annotated[
        bool, typer.Option("--redraft", help="Re-write drafts for founders already drafted.")
    ] = False,
    config_dir: ConfigDirOpt = None,
) -> None:
    """Stage draft: email, LinkedIn note/DM and X DM per founder (nothing is sent)."""
    cfg, env = _load(config_dir)
    try:
        drafter = get_drafter(cfg, env)
    except OutreachError as exc:
        _fail(f"draft failed: {type(exc).__name__}: {exc}", 1)
    store = drafter.store
    if redraft:
        for cid in company_id:
            for f in store.list_founders(cid):
                if f.stage in (Stage.DRAFT, Stage.GATE):
                    f.stage = Stage.VERIFY
                    store.update_founder(f)
    results = drafter.run(company_id)
    failed = 0
    for fid, res in results.items():
        if not res.ok:
            failed += 1
            print(f"{'failed':<10} {fid}  {res.error}")
        elif res.data.get("skipped"):
            print(f"{'skipped':<10} {fid}  already drafted (use --redraft)")
        else:
            print(f"{'done':<10} {fid}  {', '.join(res.data['channels']) or 'no channels'}")
    for cid in company_id:
        path = write_review(store, cid)
        print(f"review file: {path}")
    print(f"draft: {len(results) - failed} ok, {failed} failed")
    if failed:
        raise typer.Exit(1)


def write_review(store: Store, company_id: str) -> Path:
    """Local review file (exports/ is git-ignored: it holds founder names)."""
    company = store.get_company(company_id)
    founders = sorted(store.list_founders(company_id), key=lambda f: f.pitch_rank or 99)
    slug = company.yc_url.rsplit("/", 1)[-1]
    lines = [f"# Drafts: {company.name}", "", f"Summary: {company.summary or '(none)'}", "",
             "## Brief", "", company.brief or "(none)", ""]  # fmt: skip
    for f in founders:
        lines += [f"## {f.pitch_rank or '-'}. {f.name} ({f.title or 'founder'}), email confidence: "
                  f"{f.confidence.value if f.confidence else 'none'}", ""]  # fmt: skip
        for d in sorted(store.list_drafts(founder_id=f.id or ""), key=lambda d: d.channel.value):
            words = word_count(d.body)
            flags = ", ".join(find_placeholders(d.body + (d.subject or ""))) or "none"
            gate = d.gate_result.value if d.gate_result else "not gated"
            notes = f": {d.gate_notes}" if d.gate_notes else ""
            lines += [f"### {d.channel.value} ({words} words, {len(d.body)} chars, "
                      f"placeholders: {flags}) gate: {gate}{notes}", ""]  # fmt: skip
            if d.subject:
                lines.append(f"Subject: {d.subject}")
                lines.append("")
            lines += [d.body, ""]
    out = Path("exports") / f"{slug}-drafts.md"
    out.parent.mkdir(exist_ok=True)
    out.write_text("\n".join(lines), encoding="utf-8")
    return out


def get_gate(cfg: AppConfig, env: EnvSettings) -> Gate:
    """Seam for tests. Without an LLM key the gate still checks, it just cannot rewrite."""
    try:
        llm = factory.build_llm(cfg, env)
    except ConfigError:
        llm = None
    return Gate(get_store(cfg, env), llm, cfg.settings.copy_, cfg.playbook,
                judge=factory.build_judge(cfg, env),
                jev_threshold=cfg.settings.jev.gate_threshold)  # fmt: skip


@app.command()
def gate(
    company_id: Annotated[
        list[str], typer.Option("--company-id", help="Company record id(s) to gate (required).")
    ],
    regate: Annotated[
        bool, typer.Option("--regate", help="Re-check founders already gated.")
    ] = False,
    config_dir: ConfigDirOpt = None,
) -> None:
    """Stage gate: check every draft, rewrite once, else queue for the operator. Never approves."""
    cfg, env = _load(config_dir)
    try:
        g = get_gate(cfg, env)
    except OutreachError as exc:
        _fail(f"gate failed: {type(exc).__name__}: {exc}", 1)
    store = g.store
    if regate:
        for cid in company_id:
            for f in store.list_founders(cid):
                if f.stage is Stage.GATE:
                    f.stage = Stage.DRAFT
                    store.update_founder(f)
    results = g.run(company_id)
    counts = {"pass": 0, "human": 0}
    failed = 0
    for fid, res in results.items():
        if not res.ok:
            failed += 1
            print(f"{'failed':<10} {fid}  {res.error}")
            continue
        if res.data.get("skipped"):
            print(f"{'skipped':<10} {fid}  already gated (use --regate)")
            continue
        for row in res.data["drafts"]:
            counts[row["result"]] = counts.get(row["result"], 0) + 1
            why = ", ".join(row["reasons"]) or "-"
            re_ = " (rewritten)" if row["rewritten"] else ""
            print(f"{row['result']:<10} {fid}  {row['channel']:<8} {why}{re_}")
    for cid in company_id:
        print(f"review file: {write_review(store, cid)}")
    print(f"gate: {counts.get('pass', 0)} pass, {counts.get('human', 0)} human, {failed} failed")
    if failed:
        raise typer.Exit(1)


def company_status(store: Store) -> list[dict[str, Any]]:
    """One row per company: stage, founders, sendable emails, drafts by gate result, approved,
    sent, and waiting_pass / waiting_human / waiting_unchecked (not approved, not sent: what
    notify asks about)."""
    rows = []
    # Bounded reads: suppressions and drafts once each, founders once per company.
    suppressions = store.list_suppressions()
    drafts_by_founder: dict[str, list[Draft]] = {}
    for d in store.list_drafts():
        drafts_by_founder.setdefault(d.founder_id, []).append(d)
    for c in store.list_companies():
        if c.id is None:
            continue
        founders = store.list_founders(c.id)
        drafts = [d for f in founders if f.id for d in drafts_by_founder.get(f.id, [])]
        sendable = sum(
            1 for f in founders
            if f.email and f.confidence and f.confidence is not Confidence.LOW
            and f.email_status is not EmailStatus.INVALID
            and not matches_suppression(suppressions, email=f.email, founder_id=f.id,
                                        linkedin_url=f.linkedin_url, x_handle=f.x_handle)
        )  # fmt: skip
        waiting = [d for d in drafts if not d.approved and d.sent_at is None]
        rows.append({
            "id": c.id, "name": c.name, "stage": c.stage.value if c.stage else "-",
            "founders": len(founders), "emails": sendable, "drafts": len(drafts),
            "pass": sum(1 for d in drafts if d.gate_result is GateResult.PASS),
            "human": sum(1 for d in drafts if d.gate_result is GateResult.HUMAN),
            "unchecked": sum(1 for d in drafts if d.gate_result is GateResult.UNCHECKED),
            "approved": sum(1 for d in drafts if d.approved and d.sent_at is None),
            "sent": sum(1 for d in drafts if d.sent_at is not None),
            "waiting_pass": sum(1 for d in waiting if d.gate_result is GateResult.PASS),
            "waiting_human": sum(1 for d in waiting if d.gate_result is GateResult.HUMAN),
            "waiting_unchecked": sum(1 for d in waiting if d.gate_result is GateResult.UNCHECKED),
        })  # fmt: skip
    return rows


@app.command()
def status(config_dir: ConfigDirOpt = None) -> None:
    """Show pipeline status per company (no founder names or emails printed)."""
    cfg, env = _load(config_dir)
    try:
        rows = company_status(get_store(cfg, env))
    except OutreachError as exc:
        _fail(f"status failed: {type(exc).__name__}: {exc}", 1)
    print(f"{'company':<16}{'stage':<11}{'founders':>9}{'emails':>7}{'drafts':>7}"
          f"{'pass':>6}{'human':>6}{'unchecked':>10}{'approved':>9}{'sent':>6}")  # fmt: skip
    for r in rows:
        left = f"{r['name'][:15]:<16}{r['stage']:<11}{r['founders']:>9}{r['emails']:>7}"
        right = (
            f"{r['drafts']:>7}{r['pass']:>6}{r['human']:>6}{r['unchecked']:>10}"
            f"{r['approved']:>9}{r['sent']:>6}"
        )
        print(left + right)


def get_sender(cfg: AppConfig, env: EnvSettings, *, dry_run: bool) -> Sender:
    """Seam for tests. A real send needs the verifier; a dry run only warns without it."""
    verifier: Verifier | None
    try:
        verifier, warnings = factory.build_verifier(cfg, env)
    except ConfigError:
        if not dry_run:
            raise
        verifier, warnings = None, []
    return Sender(
        get_store(cfg, env), factory.build_mailer(env), cfg.guardrails,
        sender_name=cfg.settings.copy_.sender_name, verifier=verifier, dns=factory.build_dns(),
        lock=factory.build_run_lock(), warnings=warnings,
        crm=None if dry_run else factory.build_crm(cfg, env),  # a dry run never writes
    )  # fmt: skip


@app.command()
def send(
    approved: Annotated[
        bool, typer.Option("--approved", help="Confirm: send only operator-approved drafts.")
    ] = False,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Check everything and show what would send.")
    ] = False,
    config_dir: ConfigDirOpt = None,
) -> None:
    """Send approved email drafts, only if every guardrail passes."""
    if not approved:
        _fail("refusing to send: pass --approved", 2)
    cfg, env = _load(config_dir)
    try:
        sender = get_sender(cfg, env, dry_run=dry_run)
        send_report = sender.run(dry_run=dry_run)
    except OutreachError as exc:
        _fail(f"send failed: {type(exc).__name__}: {exc}", 1)
    for w in send_report.warnings:
        print(f"warning: {w}")
    if send_report.domain_problems:
        print(f"sending domain not ready: {', '.join(send_report.domain_problems)}")
    for did in send_report.sent:
        print(f"{'sent':<10} {did}")
    for did in send_report.previewed:
        print(f"{'would send':<10} {did}")
    for did, reasons in send_report.blocked.items():
        print(f"{'blocked':<10} {did}  {', '.join(reasons)}")
    for did in send_report.unresolved:
        print(f"unresolved {did}  check the AgentMail sent folder, "
              "then set sent_at or clear send_attempt_at")  # fmt: skip
    if send_report.error:
        print(f"stopped: {send_report.error}")
    mode = "dry run" if dry_run else "send"
    print(f"{mode}: {len(send_report.sent)} sent, {len(send_report.previewed)} would send, "
          f"{len(send_report.blocked)} blocked")  # fmt: skip
    if send_report.error or send_report.unresolved:
        raise typer.Exit(1)


def get_tracker(cfg: AppConfig, env: EnvSettings, *, with_inbox: bool) -> Tracker:
    """Seam for tests. sync-replies alerts interested, referral and human replies."""
    inbox = factory.build_inbox(env) if with_inbox else None
    sender = env.value("AGENTMAIL_INBOX") or ""
    return Tracker(get_store(cfg, env), inbox, cfg.guardrails, sender_address=sender,
                   state=factory.build_state_store(),
                   classifier=factory.build_reply_classifier(cfg, env) if with_inbox else None,
                   min_confidence=cfg.settings.jev.reply_min_confidence,
                   notifier=factory.build_notifier(env) if with_inbox else None,
                   alert_classes=SYNC_ALERT_CLASSES,
                   crm=factory.build_crm(cfg, env) if with_inbox else None)  # fmt: skip


SYNC_ALERT_CLASSES = ("interested", "referral", "human")


@app.command("sync-replies")
def sync_replies(
    config_dir: ConfigDirOpt = None,
    full_rescan: Annotated[
        bool, typer.Option("--full-rescan", help="Ignore the inbox cursor once.")
    ] = False,
) -> None:
    """Pull replies and bounces from the inbox; opt-outs are suppressed on every channel."""
    cfg, env = _load(config_dir)
    try:
        sync_report = get_tracker(cfg, env, with_inbox=True).sync(full_rescan=full_rescan)
    except OutreachError as exc:
        _fail(f"sync failed: {type(exc).__name__}: {exc}", 1)
    classes = ", ".join(f"{k} {v}" for k, v in sorted(sync_report.replies.items())) or "none"
    print(f"replies: {classes}")
    print(f"bounces: {sync_report.bounces}  suppressed now: {sync_report.suppressed}  "
          f"already recorded: {sync_report.skipped_seen}  not ours: {sync_report.unmatched}  "
          f"needs review: {sync_report.review}")  # fmt: skip
    if sync_report.incomplete:
        print("inbox scan incomplete: re-run sync-replies", file=sys.stderr)
        raise typer.Exit(1)


@app.command()
def report(config_dir: ConfigDirOpt = None) -> None:
    """Performance: sent, replies, bounces, opt-outs by company, role and copy source."""
    cfg, env = _load(config_dir)
    try:
        groups = get_tracker(cfg, env, with_inbox=False).report()
    except OutreachError as exc:
        _fail(f"report failed: {type(exc).__name__}: {exc}", 1)
    if not any(groups.values()):
        print("report: nothing sent yet")
        return
    for group, rows in groups.items():
        print(f"\nby {group}")
        print(f"  {'key':<44}{'sent':>5}{'reply':>6}{'rate':>7}{'int':>5}{'opt':>5}{'bnc':>5}")
        for r in rows:
            key = str(r["key"])[:43]
            left = f"  {key:<44}{r['sent']:>5}{r['replied']:>6}{r['reply_rate']:>7.0%}"
            print(left + f"{r['interested']:>5}{r['opt_out']:>5}{r['bounced']:>5}")


@app.command()
def failures(
    since: Annotated[
        str, typer.Option("--since", help="Window: 30m, 12h, 1d or 2w (default 1d).")
    ] = "1d",
    config_dir: ConfigDirOpt = None,
) -> None:
    """Failed stage runs grouped by stage and error class, with the fix (ids only)."""
    from outreach.domain.failures import GUIDE
    from outreach.domain.runs import failure_report, parse_since

    try:
        window = parse_since(since)
    except ValueError as exc:
        _fail(str(exc), 2)
    cfg, env = _load(config_dir)
    try:
        runs = get_store(cfg, env).list_runs(datetime.now(UTC) - window)
    except OutreachError as exc:
        _fail(f"failures failed: {type(exc).__name__}: {exc}", 1)
    rows = failure_report(runs)
    label = since.strip().lower()
    if not rows:
        print(f"no failed stage runs in the last {label}")
        return
    total = sum(r.count for r in rows)
    print(f"{total} failed stage runs in the last {label}, by stage and error class:")
    for r in rows:
        last = r.last_at.strftime("%Y-%m-%d %H:%M UTC") if r.last_at else "?"
        print(f"\n{r.stage}  {r.error_class}  x{r.count}  last {last}")
        print(f"  companies: {', '.join(r.companies) or '-'}")
        if r.founders:
            print(f"  founders: {', '.join(r.founders)}")
        if r.last_reason:
            print(f"  last reason: {r.last_reason}")
        if r.fix:
            print(f"  Fix: {r.fix}")
    print(f"\nGuide: {GUIDE}")


@app.command()
def notify(config_dir: ConfigDirOpt = None) -> None:
    """Post the approval summary (Slack if configured, else here)."""
    cfg, env = _load(config_dir)
    try:
        rows = company_status(get_store(cfg, env))
        review = {r["id"]: r["waiting_human"] + r["waiting_unchecked"] for r in rows}
        waiting = [r for r in rows if r["waiting_pass"] + review[r["id"]]]
        lines = ["Drafts waiting for approval (Airtable > drafts, tick `approved`):"]
        lines += [f"- {r['name']}: {r['waiting_pass']} pass, {review[r['id']]} need review"
                  for r in waiting]  # fmt: skip
        if not waiting:
            lines = ["No drafts waiting for approval."]
        factory.build_notifier(env).post("\n".join(lines))
    except OutreachError as exc:
        _fail(f"notify failed: {type(exc).__name__}: {exc}", 1)


# ---------- Phase 2: Temporal (docs/temporal.md) ----------

schedule_app = typer.Typer(no_args_is_help=True, help="Temporal Schedules (Phase 2).")
app.add_typer(schedule_app, name="schedule")


async def get_temporal_client(env: EnvSettings) -> Any:
    """Seam for tests. Temporal Cloud: API key + TLS from TEMPORAL_* env (ConfigError if
    missing). Imported lazily so Phase 1 commands never load the Temporal SDK."""
    from outreach.workers.client import TemporalSettings, connect

    return await connect(TemporalSettings.from_env(env))


def _require_temporal_env(env: EnvSettings) -> None:
    from outreach.workers.client import required_temporal_env

    try:
        env.require(*required_temporal_env(env))
    except ConfigError as exc:
        _fail(f"config error: {exc}", 2)


@app.command()
def worker(
    queue: Annotated[
        str, typer.Option("--queue", help="Task queue to poll: pipeline or social.")
    ] = "pipeline",
    check: Annotated[
        bool,
        typer.Option("--check", help="Check env + Temporal connectivity, then exit 0/1/2."),
    ] = False,
    config_dir: ConfigDirOpt = None,
) -> None:
    """Run a Temporal worker until SIGTERM / Ctrl+C (Render: see docs/render.md).
    JSON logs go to stdout. Missing env vars fail fast (exit 2, names only)."""
    import asyncio

    from outreach.workers import worker as worker_mod
    from outreach.workers.client import TEMPORAL_CLIENT_ERRORS
    from outreach.workers.preflight import check_worker_env

    if queue not in worker_mod.QUEUES:
        _fail(f"unknown queue {queue!r}: use one of {', '.join(worker_mod.QUEUES)}", 2)
    cfg, env = _load(config_dir)
    setup_logging(stream="stdout")
    try:
        check_worker_env(queue, cfg, env)
    except ConfigError as exc:
        _fail(f"config error: {exc}", 2)
    if not check:
        from outreach.services import sentry

        sentry.init_sentry(env, "worker")  # off without SENTRY_DSN

    async def main() -> str:
        client = await get_temporal_client(env)
        if not check:
            await worker_mod.run_worker(client, queue, cfg, env)
        return str(client.namespace)

    action = "worker check" if check else "worker"
    try:
        namespace = asyncio.run(main())
    except ConfigError as exc:
        _fail(f"config error: {exc}", 2)
    except TEMPORAL_CLIENT_ERRORS as exc:  # type name only: never the address detail or key
        _fail(f"{action} failed: {type(exc).__name__}", 1)
    except KeyboardInterrupt:  # Ctrl+C before the signal handlers are installed
        if check:  # nothing was verified: never report success
            _fail("worker check interrupted", 1)
        print("worker stopped")
        return
    if check:
        print(f"worker check ok: queue={queue} namespace={namespace}")


def run_web_server(app: Any, host: str, port: int) -> None:
    """Seam for tests. uvicorn without its own log config (our JSON logs), no access log
    (it would print query strings) and no Server header."""
    import uvicorn

    uvicorn.run(app, host=host, port=port, log_config=None, access_log=False,
                server_header=False)  # fmt: skip


@app.command()
def web(
    port: Annotated[
        int, typer.Option("--port", envvar="PORT", help="Port to listen on (Render sets PORT).")
    ] = 10000,
    config_dir: ConfigDirOpt = None,
) -> None:
    """Run the webhooks + dashboard service until Ctrl+C (Render: see docs/web.md).
    JSON logs go to stdout. Missing or bad secrets fail fast (exit 2, names only)."""
    from outreach.services import sentry
    from outreach.web import create_app

    cfg, env = _load(config_dir)
    setup_logging(stream="stdout")
    sentry.init_sentry(env, "web")  # before the app: a startup crash is reported too
    try:
        web_app = create_app(cfg, env)
    except ConfigError as exc:
        _fail(f"config error: {exc}", 2)
    # Render routes public traffic to 0.0.0.0:$PORT; binding only localhost would refuse it.
    run_web_server(web_app, "0.0.0.0", port)  # noqa: S104


@schedule_app.command("apply")
def schedule_apply(config_dir: ConfigDirOpt = None) -> None:
    """Create or update the daily_batch Schedule (sequence.schedule_time, guardrails tz)."""
    import asyncio

    from outreach.workers.client import TEMPORAL_CLIENT_ERRORS
    from outreach.workers.schedule import apply_schedule
    from outreach.workflows.contract import SCHEDULE_ID

    cfg, env = _load(config_dir)
    _require_temporal_env(env)

    async def main() -> str:
        return await apply_schedule(await get_temporal_client(env), cfg)

    try:
        result = asyncio.run(main())
    except ConfigError as exc:
        _fail(f"config error: {exc}", 2)
    except TEMPORAL_CLIENT_ERRORS as exc:  # connection / RPC failures (type only: never the key)
        _fail(f"schedule apply failed: {type(exc).__name__}", 1)
    print(f"schedule {SCHEDULE_ID} {result}: {cfg.settings.sequence.schedule_time} "
          f"{cfg.guardrails.timezone}")  # fmt: skip


@app.command()
def suppress(
    reason: Annotated[SuppressionReason, typer.Option("--reason", help="Why contact stops.")],
    email: Annotated[str | None, typer.Option("--email")] = None,
    linkedin: Annotated[str | None, typer.Option("--linkedin")] = None,
    x: Annotated[str | None, typer.Option("--x", help="X handle or URL.")] = None,
    founder_id: Annotated[str | None, typer.Option("--founder-id")] = None,
    config_dir: ConfigDirOpt = None,
) -> None:
    """Stop all contact with a person forever (unsubscribe, not interested, bounce)."""
    if not (email or linkedin or x or founder_id):
        _fail("pass at least one of --email, --linkedin, --x, --founder-id", 2)
    hashes = identity_hashes(email=email, linkedin_url=linkedin, x_handle=x)
    given = sum(1 for v in (email, linkedin, x) if v)
    if given and len(hashes) < given:
        _fail("an identifier did not parse (check email / linkedin /in/ URL / X handle)", 2)
    cfg, env = _load(config_dir)
    now = datetime.now(UTC)
    try:
        store = get_store(cfg, env)
        record: Suppression | None = None
        if founder_id:
            try:
                founder = store.get_founder(founder_id)
            except NotFoundError:
                founder = None
            if founder is not None:
                base = suppression_for(founder, reason, now)
                merged = {**base.model_dump(exclude={"id"}), **hashes}
                record = Suppression.model_validate(merged)
        if record is None:
            record = Suppression(founder_id=founder_id, reason=reason, at=now, **hashes)
        saved = store.add_suppression(record)
    except OutreachError as exc:
        _fail(f"suppress failed: {type(exc).__name__}: {exc}", 1)
    print(f"suppressed: {saved.id}")


# ---------- sandbox (docs/sandbox.md) ----------

sandbox_app = typer.Typer(
    no_args_is_help=True,
    help="Sandbox mode (SANDBOX_EMAIL): every email goes to one test inbox; undo with cleanup.",
)
app.add_typer(sandbox_app, name="sandbox")


def get_ledger() -> SandboxLedger:
    """Seam for tests."""
    return factory.build_ledger()


def get_cleanup_store(cfg: AppConfig, env: EnvSettings) -> Store:
    """Seam for tests. The raw store: cleanup must reach the records, not the recorder."""
    return factory.build_raw_store(cfg, env)


@sandbox_app.command("status")
def sandbox_status(config_dir: ConfigDirOpt = None) -> None:
    """Sandbox ON/OFF, the target inbox and what the ledger holds."""
    _cfg, env = _load(config_dir)
    target = sandbox_target(env)
    try:
        ledger = get_ledger()
        entries = ledger.entries()
        counts = ledger.counts()
    except OutreachError as exc:
        _fail(f"sandbox status failed: {type(exc).__name__}: {exc}", 1)
    print(f"sandbox: {'ON' if target else 'OFF'}")
    print(f"target inbox: {target or '-'}")
    print(f"ledger: {len(entries)} entries")
    for table, c in counts.items():
        unfinished = f", {c['pending']} unfinished" if c["pending"] else ""
        print(f"  {table}: {c['created']} created, {c['updated']} updated{unfinished}")
    if entries and target is None:
        print("warning: ledger not clean, run `outreach sandbox cleanup`")


def _print_cleanup(report: CleanupReport) -> None:
    for a in report.actions:
        print(f"{a.kind:<9}{a.table} {a.id}" + (f" {a.detail}" if a.detail else ""))
    for fid, still in sorted(report.founders_after.items()):
        print(f"founder {fid} still suppressed: {'yes' if still else 'no'}")
    for did in report.still_approved:
        print(f"warning: draft {did} is still approved, untick it in Airtable "
              "before sandbox is turned off")  # fmt: skip
    prefix = "dry run: would " if report.dry_run else "cleanup: "
    print(f"{prefix}delete {report.count('delete')}, restore {report.count('restore')}, "
          f"{report.count('gone')} gone, {report.count('skip')} skipped, "
          f"{report.count('conflict')} conflicts, {report.count('error')} errors")  # fmt: skip


@sandbox_app.command("cleanup")
def sandbox_cleanup(
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Show what cleanup would do; change nothing.")
    ] = False,
    config_dir: ConfigDirOpt = None,
) -> None:
    """Delete the records the sandbox created and restore the fields it changed."""
    cfg, env = _load(config_dir)
    if cfg.settings.providers.store == "memory":
        _fail("sandbox cleanup: providers.store is memory, nothing persists", 2)
    try:
        report = run_cleanup(get_cleanup_store(cfg, env), get_ledger(), dry_run=dry_run)
    except OutreachError as exc:
        _fail(f"sandbox cleanup failed: {type(exc).__name__}: {exc}", 1)
    _print_cleanup(report)
    if not report.ok:
        raise typer.Exit(1)


if __name__ == "__main__":  # pragma: no cover
    app()
