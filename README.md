# Hestia

> **Public launch is held.** The $40/AI/payment language below is proposed positioning,
> not an approved live contract. Keep every release candidate private and test-mode until
> D1-D5, the non-bypassable runtime authorization boundary, custom-domain edge review,
> and SQLite runtime patch evidence are closed.

**Everything you need to run a professional photography studio - fully hosted,
AI-powered, and maintained for you, only $40/month.**

Hestia is the all-in-one command center for growing photography studios. It brings
inquiry, booking, contracts, questionnaires, galleries, AI culling/offers, invoices,
payments, fulfillment, and retention into one lightweight hosted product.

**14-day free trial. One flat paid plan. Cancel anytime. No tiers.**

> Product doctrine: [`docs/HESTIA-DOCTRINE.md`](docs/HESTIA-DOCTRINE.md)
> Strategy and wedge: [`docs/COMPETITIVE-STRATEGY.md`](docs/COMPETITIVE-STRATEGY.md)
> Agents and contributors: read [`AGENTS.md`](AGENTS.md) first.

## Quickstart

Run it locally in under a minute — no external keys needed (every provider seam
defaults to a mock):

```bash
python3.12 -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env
bash scripts/start-hestia.sh    # → http://localhost:8500 (open /demo for the buyer tour)
```

Full URLs and provider wiring: [Local Development](#local-development). Going to
production instead? [`docs/launch-checklist.md`](docs/launch-checklist.md).

---

## The Offer

**Hestia Studio - $40/month**

For less than the cost of one typical gallery or booking tool, a studio gets the
full hosted operating system:

| Replaces | Hestia includes |
|----------|-----------------|
| Booking scheduler | Public booking pages, availability rules, confirmations, reminders |
| Mini-session launch tools | Limited booking drops, fixed spots, deposits, CRM leads, confirmations |
| Sales assistant | Lead intelligence cockpit that ranks hot leads by source, urgency, money, and booking signals |
| CRM spreadsheet | Clients, projects, timelines, tags, notes, files, statements |
| Client portal | Client action room for signatures, payments, forms, sessions, galleries, albums, files, and reviews |
| Proposal app | Package-backed proposals with view tracking, automated follow-up nudges, agreement, and deposit |
| Contract tool | Templates, sent agreements, typed e-signature, audit trail |
| Intake forms | Questionnaires, reusable templates, client portal responses |
| Gallery host | Native galleries, delivery links, proofing, favorites, comments, selection packets |
| AI helper apps | Culling, hero picks, metadata, offer curation, album drafts, copy |
| Gallery sales automation | Ready-to-monetize gallery queue, one-click campaigns, and cooldown-safe print offer emails |
| Invoicing app | Invoices, payment plans, deposits, receipts, Stripe checkout |
| Retention chores | Review/referral flywheel, rebooking reminders, reconnect surfaces, owner digest |

The promise is simple: **one login, one bill, one maintained studio command center.**

## Who It Is For

Hestia is built for solo and small-studio photographers who are past "just taking
photos" and need a professional workflow without stitching together 5-7 separate
apps.

The first hosted presets target:

- **Wedding photographers** who need inquiries, consultations, contracts, deposits,
  mini-session drops, galleries, albums, sales, and anniversary retention.
- **Portrait & family photographers** who need mini-session drops, full sessions,
  deposit-backed booking, AI-culled proof galleries, artwork sales, and annual
  rebooking.
- **Food & beverage photographers** who need menu launches, campaign days,
  recurring content retainers, licensing-friendly intake, and repeat client loops.
- **Real-estate photographers** who need fast booking, property intake, delivery,
  invoice collection, and broker/agent rebooking.

## The Customer Journey

```text
signup -> email verification -> onboarding preset -> trial cockpit
  -> public studio site -> inquiry/booking -> proposal -> contract + deposit
  -> questionnaire -> shoot -> gallery -> AI offer -> order/payment
  -> fulfillment -> review/rebooking/retention
```

Every step is tenant-scoped and built into the same FastAPI/Jinja/HTMX app.

## The Magic Moment

A photographer uploads a gallery and gets a client-ready offer URL within seconds.
The offer is generated from the gallery's AI vision signal and is idempotent, so
re-processing never creates duplicate client links.

```bash
bash scripts/dogfood-hestia.sh
```

Example output:

```text
MAGIC MOMENT
   offer URL : http://127.0.0.1:8590/s/dogfood-studio/...
   vision->offer in 0.4s
   idempotent: re-process produced the same link
```

## Hosted Release Candidate (Held)

Hestia has the architecture for a solo-founder hosted product, but the current candidate
is for private, test-mode rehearsal only:

- Dockerized FastAPI app
- Caddy reverse proxy
- SQLite WAL on a persistent volume
- Tenant isolation through shared tenant IDs and storage namespaces
- Optional wildcard studio subdomains
- Stripe subscriptions locked to the flat $40/month plan
- Operator trial conversion cockpit for activation and churn-risk signals
- First-party signup attribution from the public demo and pricing pages
- Shareable public beta landing page for the $40/month hosted offer
- 14-day trial proof plan showing concrete setup, booking, gallery, offer, and follow-up outcomes
- Public SEO, canonical URL, Open Graph, and Twitter metadata for polished shared links
- Public beta interest capture with private invite links and interest-to-trial conversion tracking
- Beta revenue pipeline from interest to paid $40/month account
- Founder weekly launch digest for pipeline, stalled studios, beta interest, and paid MRR
- Full Stripe subscription lifecycle sync: trial start, trial→paid conversion,
  failed-card grace (past_due) with polite dunning emails, and cancel downgrade
- Automatic outreach sweeps on shared audit cooldowns: trial-ending nudges,
  failed-card dunning, and one-click batch beta invites (oldest leads first)
- Daily WAL-safe SQLite backups from a dedicated compose service, with mandatory
  DB↔local-media recovery manifests, a drilled restore script, and a runbook
  ([`docs/backup-restore.md`](docs/backup-restore.md)); S3/R2 still requires
  provider-native versioned snapshot evidence
- In-app launch operations runbook with preflight, smoke, dogfood, and share-link commands
- Founder demo mode that seeds polished wedding, portrait, food & beverage, and real-estate sample studios — each with a processed showcase gallery (vision analyses, applied AI cull, delivery, and an album in client review), and every public demo tour links to its live seeded studio
- Client action room that ranks every client next step across sign, pay, book, answer, review, download, and testimonial flows
- Growth flywheel that finds happy clients from paid/delivered work and sends a review + referral ask
- Gallery sales automation that spots delivered galleries with offer links and emails limited-time print campaigns without duplicate sends
- Mock-first provider seams for safe local and staging runs

```bash
cp .env.production.example .env
# fill the four SET_ME groups; keep DNS and public ingress closed
docker compose up --build -d
```

Compose publishes ports 80/443 on all interfaces, so a host firewall or source allowlist
must provide the private boundary. Do not activate wildcard DNS yet. After the launch
holds close, `*.yourdomain.com` can point to Caddy; with
`HESTIA_DOMAIN=yourdomain.com`, a studio with slug `oak-room` is then reachable at:

```text
https://oak-room.yourdomain.com
https://yourdomain.com/studio/oak-room
```

Custom domains are prepared from `/settings/account` with a CNAME target and TXT
verification token. Operators verify DNS from the admin tenant detail page before
the custom domain routes publicly.

## Trial, Billing, And Account Flow

Hosted customers move through the product with minimal setup:

1. `/signup` creates the studio and owner account.
2. Email verification signs the owner in and opens `/onboarding`.
3. `/onboarding` installs the wedding, portrait, food & beverage, or real-estate preset.
4. `/dashboard` shows the hosted studio cockpit and next launch action.
5. `/settings/billing` starts the 14-day trial.
6. `/settings/account` shows studio URLs, custom-domain readiness, and billing actions.

The billing implementation intentionally exposes only one paid plan:

```text
Hestia Studio
14-day free trial
$40/month after trial
Cancel anytime
No paid tiers
```

In mock mode, billing is deterministic and local. With
`HESTIA_SUBSCRIPTION_BACKEND=stripe`, checkout and billing portal sessions use
Stripe while keeping the app logic behind the same subscription seam.

## Modules Included

Hestia is a modular monolith, not a bundle of disconnected services.

| Module | Owns |
|--------|------|
| `studio` | Public studio site and inquiries |
| `crm` | Clients, projects, tags, files, timelines |
| `scheduler` | Availability, booking, confirmations, reminders |
| `mini_sessions` | Limited booking drops with fixed slots, deposits, and CRM handoff |
| `proposals` | Package-backed proposals, accept flow, automated nudges, linked agreement + deposit invoice |
| `dashboard` | Trial cockpit, launch path, lead intelligence cockpit, proposal conversion analytics, digest-ready attention queue |
| `contracts` | Contract templates, sent agreements, e-signature |
| `questionnaires` | Intake forms, answers, reusable templates |
| `galleries` / `storage` | Gallery hosting, uploads, delivery |
| `proofing` | Favorites, comments, client selections, album/print selection packets |
| `vision` | Culling, keywords, hero scoring, AI signal |
| `sales` / `campaigns` | AI-curated offers, sales campaigns, offer links |
| `orders` / `fulfillment` | Paid orders and print-lab seam |
| `albums` | Draft album spreads with code validation |
| `content` / `products` | Captions, shot lists, marketing packs, packshots |
| `invoices` / `payments` | Invoices, deposits, payment plans, Stripe seam |
| `portal` | One branded client hub with a ranked client action room |
| `growth` / `automations` | Review/referral flywheel, workflow rules, delayed retention, owner digest |
| `subscriptions` | Flat hosted SaaS billing |
| `pipeline` / `jobs` | Durable background processing |

## Local Development

The local template is deliberately non-SaaS, mock-first, and the launcher binds
`127.0.0.1` by default. An explicit exported `HESTIA_HOST` can override the bind;
do not use that as a hosted-launch shortcut.

```bash
python3.12 -m venv .venv
. .venv/bin/activate
pip install --require-hashes -r requirements/dev.lock
pip install --no-deps --no-build-isolation -e .
cp .env.example .env
bash scripts/start-hestia.sh
```

Useful URLs:

- `/` landing
- `/demo` public buyer tours for the wedding, portrait & family, food & beverage, and real-estate workflows
- `/pricing` flat $40/month value stack and trial conversion page
- `/beta` shareable public beta landing page with first-party attribution and embedded access request
- Public beta and pricing pages include a 14-day trial proof plan for client-to-cash launch outcomes
- `/interest` compatibility beta access form for existing links
- `/invite/{token}` private beta invite signup path for approved interest leads
- `/signup` hosted signup when `HESTIA_SIGNUP_ENABLED=true`
- `/login` owner login
- `/dashboard` studio command center
- `/settings/account` hosted account, URLs, custom domain, billing actions
- `/settings/billing` flat plan billing page
- `/admin` operator admin with `HESTIA_API_TOKEN`
- `/admin/launch` beta launch kit with founder operating checklist, launch operations runbook, founder demo mode, beta revenue pipeline, weekly launch digest, beta interest leads, private invite emails, cohort summary, tagged invite links, CSV export, cooldown-safe trial nudges, and owner follow-up queue
- `/admin/trials` trial conversion cockpit for stalled and activated studios; tenant detail includes a beta conversion timeline
- `/healthz` liveness
- `/readyz` readiness

## Provider Seams

Everything runs without external keys by default.

| Seam | Env | Default | Real provider |
|------|-----|---------|---------------|
| Vision / Album / Content / Product | `HESTIA_*_BACKEND` | `mock` | `xai` |
| Storage | `HESTIA_STORAGE_BACKEND` | `local` | `s3` |
| Payments | `HESTIA_PAYMENTS_BACKEND` | `mock` | `stripe` |
| Subscriptions | `HESTIA_SUBSCRIPTION_BACKEND` | `mock` | `stripe` |
| Email | `HESTIA_EMAIL_BACKEND` | `mock` | `smtp` |
| Print fulfillment | `HESTIA_FULFILLMENT_BACKEND` | `mock` | `lab` |

The current live-vision allowance is usage-bound: when vision uses `xai`, the defaults
fund one live gallery per studio up to 150 images, then later galleries fall back to
mock cull. It is not tied to trial state and is not approved public packaging.
[`docs/HUMAN-DECISIONS.md`](docs/HUMAN-DECISIONS.md) D1 defines the recommended
trial-state contract and the implementation required before that claim can ship.
Product-photo edits use the separate `HESTIA_XAI_IMAGE_MODEL` setting (default
`grok-imagine-image-quality`). Hestia streams provider responses through a hard
byte cap, accepts only bounded and fully decodable JPEG/PNG rasters, then
deterministically crops, resizes, and re-encodes each result to its marketplace
preset. A transparent preset still requires real nonopaque pixels.

Real backends should fail loudly in logs and degrade to safe behavior where the
product path allows it. Billing and payment secrets stay in untracked environment
files.

## Architecture

Hestia is a lightweight hosted SaaS built with:

- FastAPI
- Jinja2 and HTMX
- SQLite with WAL
- Forward-only migrations with a migration ledger
- Tenant-scoped data model
- Structured JSON logs with request IDs
- Durable SQLite-backed job queue with retry and crash reclaim
- Local/S3 storage seam
- Stripe-ready payment and subscription seams

Details: [`docs/architecture.md`](docs/architecture.md)

## Verification

```bash
bash scripts/ci-smoke.sh        # ruff + pytest + health/privacy + magic-moment dogfood
bash scripts/coverage.sh        # blocking hosted-CI aggregate line-coverage floor
bash scripts/dogfood-hestia.sh  # end-to-end magic moment smoke
bash scripts/wheel-smoke.sh     # build, install, and boot the distributable artifact
bash scripts/container-smoke.sh # build and boot the non-root production container
bash scripts/lock-dependencies.sh --check  # prove Python 3.12 locks match their declared inputs
python -m pip_audit --strict --require-hashes --disable-pip \
  --vulnerability-service=pypi -r requirements/runtime.lock  # production CVE gate
bash scripts/hosted-preflight.sh --url https://yourdomain.com
python -m hestia.migration_audit /path/to/restored-snapshot.db  # never the live WAL path
```
Migration-audit input and exit semantics are documented in
[`docs/backup-restore.md`](docs/backup-restore.md); the command is diagnostic only and
does not apply or repair migrations.

The test suite covers tenant isolation, hosted routing, public demo, beta landing, trial proof plan, and pricing
pages, first-party signup attribution, private beta invites, beta launch kit, flat-plan billing, signup,
onboarding presets, beta revenue pipeline, founder weekly launch digest, trial conversion analytics, custom domains, proposal accept
flows, offer idempotency, public tokens, payments, client portal flows, and safe
mock-provider operation.

`scripts/hosted-preflight.sh` reads the same `.env`/environment values as the app
and fails on hosted blockers: default secrets, non-HTTPS public URL, missing hosted
domain, wrong $40/month or 14-day trial contract, missing Stripe subscription
secrets, mock email for signup verification, unwritable volumes, missing Docker/Caddy
assets, failing `/healthz`/`/readyz` probes, a stale backup artifact (a dead backup loop
is a launch blocker), or a live `robots.txt` missing the client-token disallows.
Set `HESTIA_PREFLIGHT_URL` or pass `--url` after the app is running.

The current preflight is configuration diagnostics, not D1-D5 authorization. It can
pass configurations that still use usage-bound AI packaging, platform Stripe invoice
Checkout, free-text durability acknowledgment, or direct S3/R2 media delivery. Until
evidence-specific release gates replace those predicates, keep the release candidate
private and test-mode even if preflight reports success.

CI smoke also enforces the privacy invariants on every run: every standalone
client-token template must carry the `noindex` meta (new token pages fail CI the
day they land without it), `robots.txt` must disallow every client-token prefix,
and the marketing landing page must stay indexable.

## Hosted Launch Checklist

The day-by-day founder runbook with exact commands lives in
[`docs/launch-checklist.md`](docs/launch-checklist.md). The condensed gate list:

Live launch remains held until the owner resolves D1-D5 in
[`docs/HUMAN-DECISIONS.md`](docs/HUMAN-DECISIONS.md). In particular, current client
invoice Checkout is not approved to process live customer funds.

1. Choose the hosted domain, but do not activate its DNS yet.
2. Prepare apex/wildcard records and firewall changes while keeping public ingress
   closed.
3. Set `HESTIA_DOMAIN` and `HESTIA_PUBLIC_URL`.
4. Generate strong `HESTIA_API_TOKEN`, `HESTIA_TENANT_KEY_PEPPER`, and
   `HESTIA_SESSION_SECRET` values.
5. Configure SMTP for controlled verification testing.
6. Use Stripe test keys and a private test webhook for the studio-subscription path;
   keep signup off and client invoice Checkout held.
7. Confirm in test mode that the $40/month subscription has a 14-day trial. D2
   separately governs the connected-studio client-payment path.
8. Follow D5 for durability: take and restore-drill the WAL-safe DB snapshot plus
   mandatory manifest, copy the DB, sidecar, and required media to a
   version-retained remote, and prove recovery from that remote. S3/R2 remains held
   until provider-native versioned object evidence replaces the local-media manifest.
9. Run `docker compose up --build -d` only behind private ingress.
10. Run `scripts/ci-smoke.sh`, `scripts/dogfood-hestia.sh`, internal `/healthz` and
    `/readyz`, and `scripts/hosted-preflight.sh` without `--url`; record the expected
    signup/invoice failures and test-key warning.
11. Create a controlled test studio through temporarily enabled private signup.
12. Install each onboarding preset once: wedding, portrait, food & beverage, real estate.
13. Start and cancel a Stripe test-mode subscription.
14. Verify custom-domain pending and admin verification flow privately.
15. After D1-D5 are approved, implemented, and verified, prove the separately approved
    non-environment runtime boundary cannot be bypassed through preflight, Admin Launch,
    signup/invites, client Checkout, the invoice webhook branch, or anonymous media.
16. Close the custom-domain/public-edge review and SQLite runtime patch-evidence gate,
    switch to approved live providers, then activate DNS/ingress and run hosted preflight
    with `--url` to zero failures and zero unexplained warnings.
17. Only then send private invites, publish launch copy, or invite the first cohort.

## X Launch Thread Outline

Draft only: do not publish this thread until the complete Day-7 release gate—not only
D1-D5—passes. Recheck every price, AI, payment, media-security, and durability claim
against the shipped path.

**Post 1**

I built Hestia for photographers who are tired of running a studio across 5-7
separate tools.

Everything you need to run a professional studio - booking, CRM, contracts,
galleries, AI offers, invoices, payments, and retention - hosted and maintained
for $40/month.

14-day free trial. No tiers.

**Post 2**

The wedge: Hestia owns the full client-to-cash workflow.

Inquiry -> booking -> proposal -> contract -> deposit -> questionnaire -> gallery
-> AI-curated offer -> payment -> fulfillment -> retention.

One studio command center instead of duct tape.

**Post 3**

The magic moment: upload a gallery and Hestia creates a client-ready offer link
from the gallery's AI signal.

No duplicate links on re-run. No extra sales tool. No manual bundle building.

**Post 4**

The first presets are built for wedding, portrait & family, food & beverage,
and real-estate photographers.

Pick your niche, and Hestia seeds booking types, packages, intake forms, draft site
copy, and sample workflow data.

**Post 5**

Why $40/month?

Because growing studios should not need a booking app, CRM, contract app, gallery
host, invoice app, AI helper, and retention spreadsheet just to look professional.

Hestia is the hosted studio OS at a flat, accessible price.

## Roadmap

The whole studio lifecycle is implemented end to end:

```text
visitor -> inquiry -> booking -> proposal -> contract -> deposit -> questionnaire
  -> shoot -> gallery -> proofing -> AI-curated offer -> sale
  -> fulfillment -> retention
```

Near-term product work:

- Add production-grade custom-domain TLS automation.
- Deepen the live vision backend for culling, duplicate detection, blink detection,
  and studio style profiles.
- Deepen the public beta and demo pages into short hosted walkthrough videos once the first
  studios have shipped real workflows.

## License

License/release truth is unresolved. `pyproject.toml` currently declares
`Proprietary`, no `LICENSE` file or `1.0.0` Git tag exists, and this repository does
not grant redistribution rights. The owner must make the explicit legal/product decision
recorded in the review plan before publication.
