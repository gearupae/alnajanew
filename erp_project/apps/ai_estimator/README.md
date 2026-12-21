# AI Estimator (isolated)

Upload a drawing PDF on the estimate create page → Claude (Opus vision) proposes estimate line
items (inventory items + quantities, grouped) as an **editable draft**. Usage is metered in tokens;
tokens are bought via Stripe (AED) with a configurable markup. The Anthropic API key and Stripe keys
live server-side in `AISettings` (Company Settings → AI Drawing Estimator).

## Everything lives here
`apps/ai_estimator/` — models, views, services, drawing (AI), billing (Stripe), templatetags, tests,
and `templates/ai_estimator/`.

## To remove the feature cleanly
1. Delete `apps/ai_estimator/` and `templates/ai_estimator/`.
2. Remove `'apps.ai_estimator'` from `INSTALLED_APPS` in `erp_project/settings.py`.
3. Remove the `path('ai/', include('apps.ai_estimator.urls'))` line in `erp_project/urls.py`.
4. In `templates/settings/company_settings.html`: remove `{% load ai_estimator_tags %}` and
   `{% ai_settings_card %}`.
5. In `templates/sales/estimate_form.html`: remove `{% load ai_estimator_tags %}`,
   `{% ai_drawing_button %}`, and `{% ai_drawing_script %}`.
6. (Optional) drop the `ai_estimator_*` tables, or leave them — nothing else references them.

`grep -rn ai_estimator` should return nothing after steps 1–5.

## Configuration (Company Settings → AI Drawing Estimator)
- **Claude API key** (stored server-side, never sent to the browser), model, enable toggle.
- **Base AED / 1,000 tokens** and **markup multiplier** (2.0 = user pays double).
- **Stripe** test/live keys + webhook signing secret. Webhook URL is shown on the card; register it
  in Stripe for `checkout.session.completed`.
- **Manual token adjustment** for testing/support (ledgered).

## Notes
- Produces a **draft** only; never auto-saves an estimate.
- Company-wide shared token wallet (singleton). Switch to per-user later by keying `TokenWallet`.
- No live Stripe charging until live keys are entered.
