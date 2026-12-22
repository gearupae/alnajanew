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
2. In `erp_project/settings.py` remove `'apps.ai_estimator'` from `INSTALLED_APPS` and the
   `AI_ESTIMATOR = {...}` block.
3. Remove the `path('ai/', include('apps.ai_estimator.urls'))` line in `erp_project/urls.py`.
4. In `templates/settings/company_settings.html`: remove `{% load ai_estimator_tags %}` and
   `{% ai_settings_card %}`.
5. In `templates/sales/estimate_form.html`: remove `{% load ai_estimator_tags %}`,
   `{% ai_drawing_button %}`, and `{% ai_drawing_script %}`.
6. (Optional) drop the `ai_estimator_*` tables, or leave them — nothing else references them.

`grep -rn ai_estimator` should return nothing after steps 1–5.

## Configuration — environment only (`.env`)
All secrets + pricing live in `settings.AI_ESTIMATOR`, read from the environment via
python-decouple (`apps/ai_estimator/config.py`). Nothing is stored in the DB or editable in the UI.
Add to the server `.env`:

```
ANTHROPIC_API_KEY=sk-ant-...
AI_ESTIMATOR_MODEL=claude-opus-4-8          # optional
AI_ESTIMATOR_BASE_AED_PER_1K=0.05           # your AED cost per 1,000 tokens
AI_ESTIMATOR_MARKUP=2                        # sell multiplier (2 = user pays double)
STRIPE_SECRET_KEY=sk_test_...
STRIPE_PUBLISHABLE_KEY=pk_test_...
STRIPE_WEBHOOK_SECRET=whsec_...
# AI_ESTIMATOR_ENABLED=True                  # optional kill-switch
```
Restart gunicorn after editing `.env`. Register the Stripe webhook (shown nowhere in the UI) at
`<host>/ai/billing/webhook/` for `checkout.session.completed`.

## Company Settings → AI Drawing Estimator card
Shows **only** the token balance, usage totals, recent token activity, and a **Buy tokens** (Stripe)
control. No keys or config are entered here.

Manual token credit/debit for support is available via the `ai_estimator:adjust_tokens` POST
endpoint (not shown in the UI) or Django admin.

## Notes
- Produces a **draft** only; never auto-saves an estimate.
- Company-wide shared token wallet (singleton). Switch to per-user later by keying `TokenWallet`.
- No live Stripe charging until live keys are entered.
