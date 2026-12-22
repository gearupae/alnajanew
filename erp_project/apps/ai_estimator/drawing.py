"""Drawing -> estimate: render PDF pages, call Claude vision, parse + match."""
import base64
import io
import json
import re

from .models import DrawingAnalysis, change_tokens
from .services import (
    AINotConfigured, InsufficientTokens, build_match_index, ensure_ready,
    inventory_catalog, match_inventory_item, wallet_balance,
)

SYSTEM_PROMPT = (
    "You are a senior LPG / gas-pipeline estimator for Al Najah Pipeline Installation (UAE). "
    "You are given the pages of an engineering drawing (plans, legends, schedules) as images, and a "
    "catalog of the company's inventory items. Produce a Bill of Quantities (estimate) for the work "
    "shown, grouped into the usual sections (e.g. STORAGE TANK, FILLING LINE, VAPOR EQUALIZING LINE, "
    "PRDP PANELS, MAIN DELIVERY LINE, GAS LEAK DETECTION, CONSUMABLES).\n\n"
    "Rules:\n"
    "- Only propose items that the drawing actually calls for. Prefer items from the provided catalog "
    "and reference them by their exact numeric id in `inventory_item_id`. If an item is clearly needed "
    "but not in the catalog, set `inventory_item_id` to null and give a clear `name`.\n"
    "- Estimate realistic integer quantities from the drawing (counts of valves, detectors, panels; "
    "pipe runs as whole units). Never invent items you cannot justify from the drawing.\n"
    "- If the drawing is missing information you need (scale, floor count, appliance count, pipe sizes), "
    "set `needs_clarification` to true and list specific `questions` instead of guessing.\n"
    "- Give a `confidence` from 0 to 1 per item.\n\n"
    "Respond with STRICT JSON only, no prose, matching exactly:\n"
    '{"needs_clarification": bool, "questions": [{"id": "q1", "text": "..."}], '
    '"project_title": "...", "notes": "...", '
    '"groups": [{"name": "SECTION NAME", "items": [{"inventory_item_id": 123 or null, '
    '"name": "item name", "make": "brand/origin", "quantity": 1, "confidence": 0.0}]}]}'
)


def render_pdf_to_images(data, max_pages=8, width=1600):
    """Render the first pages of a PDF to PNG base64 strings. Requires PyMuPDF."""
    import fitz  # PyMuPDF

    images = []
    doc = fitz.open(stream=data, filetype='pdf')
    try:
        total = doc.page_count
        for i in range(min(total, max_pages)):
            page = doc.load_page(i)
            rect = page.rect
            zoom = (width / rect.width) if rect.width else 1.0
            zoom = max(0.5, min(zoom, 4.0))
            pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), alpha=False)
            images.append({
                'media_type': 'image/png',
                'data': base64.b64encode(pix.tobytes('png')).decode('ascii'),
            })
        return images, total
    finally:
        doc.close()


def _client(settings_obj):
    import anthropic
    return anthropic.Anthropic(api_key=settings_obj.anthropic_api_key)


def _user_content(images, catalog, answers):
    blocks = []
    for img in images:
        blocks.append({
            'type': 'image',
            'source': {'type': 'base64', 'media_type': img['media_type'], 'data': img['data']},
        })
    text = (
        'INVENTORY CATALOG (JSON array of {id, code, name, brand, price}):\n'
        + json.dumps(catalog, ensure_ascii=False)
        + '\n\nAnalyze the drawing pages above and return the estimate JSON.'
    )
    if answers:
        text += ('\n\nThe user provided these project details (answers to the standard questions). '
                 'Use them as authoritative for building type, floor/unit counts, tank size, etc.:\n'
                 + json.dumps(answers, ensure_ascii=False))
        text += '\nDo not ask these again. Only set needs_clarification for something genuinely missing beyond these.'
    blocks.append({'type': 'text', 'text': text})
    return blocks


def _extract_json(text):
    text = (text or '').strip()
    # strip code fences
    text = re.sub(r'^```(?:json)?', '', text).strip()
    text = re.sub(r'```$', '', text).strip()
    try:
        return json.loads(text)
    except Exception:
        # fall back to the first {...} block
        m = re.search(r'\{.*\}', text, re.DOTALL)
        if m:
            return json.loads(m.group(0))
        raise


def _estimate_token_need(settings_obj, n_images):
    # conservative: ~1700 input tokens/image + prompt + full output budget
    return int(n_images) * 1700 + 2500 + int(settings_obj.max_tokens_per_call)


def analyze(file_bytes, filename, answers=None, user=None, client=None):
    """Run one analysis. Returns a result dict for the browser.

    Raises AINotConfigured / InsufficientTokens for the view to translate.
    """
    cfg = ensure_ready()

    images, page_count = render_pdf_to_images(
        file_bytes, max_pages=cfg.max_pages, width=cfg.image_width
    )
    if not images:
        raise ValueError('Could not read any pages from the PDF.')

    need = _estimate_token_need(cfg, len(images))
    if wallet_balance() < need:
        raise InsufficientTokens(
            f'Not enough tokens: this analysis needs about {need:,} but the balance is '
            f'{wallet_balance():,}. Please top up in Company Settings.'
        )

    catalog = inventory_catalog()
    client = client or _client(cfg)

    analysis = DrawingAnalysis.objects.create(
        user=user, filename=filename or '', page_count=page_count, status='pending',
    )
    try:
        resp = client.messages.create(
            model=cfg.model,
            max_tokens=cfg.max_tokens_per_call,
            system=SYSTEM_PROMPT,
            messages=[{'role': 'user', 'content': _user_content(images, catalog, answers)}],
        )
    except Exception as exc:
        analysis.status = 'error'
        analysis.error = str(exc)
        analysis.save(update_fields=['status', 'error'])
        raise

    # usage + metering
    usage = getattr(resp, 'usage', None)
    in_tok = int(getattr(usage, 'input_tokens', 0) or 0)
    out_tok = int(getattr(usage, 'output_tokens', 0) or 0)
    analysis.input_tokens, analysis.output_tokens = in_tok, out_tok

    balance_after = change_tokens(
        -(in_tok + out_tok), kind='consume', user=user,
        note=f'Drawing analysis ({filename or "drawing.pdf"})',
        meta={'analysis_id': analysis.id, 'input': in_tok, 'output': out_tok},
    )

    # parse model output
    raw_text = ''
    for block in getattr(resp, 'content', []) or []:
        if getattr(block, 'type', None) == 'text':
            raw_text += getattr(block, 'text', '')
    try:
        data = _extract_json(raw_text)
    except Exception as exc:
        analysis.status = 'error'
        analysis.error = f'Could not parse AI response: {exc}'
        analysis.result = {'raw': raw_text[:4000]}
        analysis.save(update_fields=['status', 'error', 'result'])
        raise ValueError('The AI response could not be parsed. Please try again.')

    result = _finalize(data, catalog)
    result['tokens'] = {'input': in_tok, 'output': out_tok, 'total': in_tok + out_tok,
                        'balance': balance_after}
    result['analysis_id'] = analysis.id

    analysis.status = 'questions' if result.get('needs_clarification') else 'done'
    analysis.result = result
    analysis.save(update_fields=['status', 'result', 'input_tokens', 'output_tokens'])
    return result


def _finalize(data, catalog):
    """Normalize AI JSON and fill inventory matches/prices."""
    index = build_match_index(catalog)
    by_id = {c['id']: c for c in catalog}

    needs = bool(data.get('needs_clarification'))
    questions = []
    for i, q in enumerate(data.get('questions') or []):
        if isinstance(q, dict):
            questions.append({'id': q.get('id') or f'q{i+1}', 'text': str(q.get('text') or '').strip()})
        elif str(q).strip():
            questions.append({'id': f'q{i+1}', 'text': str(q).strip()})
    questions = [q for q in questions if q['text']]

    groups = []
    for g in data.get('groups') or []:
        items = []
        for it in (g.get('items') or []):
            name = str(it.get('name') or '').strip()
            make = str(it.get('make') or '').strip()
            try:
                qty = float(it.get('quantity') or 0)
            except (TypeError, ValueError):
                qty = 0
            inv_id = it.get('inventory_item_id')
            if inv_id not in by_id:
                inv_id = match_inventory_item(name, make, index)
            price = str(by_id[inv_id]['price']) if inv_id in by_id else '0'
            items.append({
                'inventory_item_id': inv_id if inv_id in by_id else None,
                'matched': inv_id in by_id,
                'name': name,
                'make': make,
                'quantity': qty if qty > 0 else 1,
                'unit_price': price,
                'confidence': it.get('confidence'),
            })
        if items:
            groups.append({'name': str(g.get('name') or '').strip(), 'items': items})

    return {
        'needs_clarification': needs and bool(questions),
        'questions': questions,
        'project_title': str(data.get('project_title') or '').strip(),
        'notes': str(data.get('notes') or '').strip(),
        'groups': groups,
    }
