(function () {
    if (window.attachSimpleRichEditor) return;

    if (!document.getElementById('simple-rich-text-style')) {
        const style = document.createElement('style');
        style.id = 'simple-rich-text-style';
        style.textContent = `
.simple-rich-wrap { border: 1px solid var(--bs-border-color, #dee2e6); border-radius: 0.375rem; background: #fff; }
.simple-rich-toolbar { display: flex; align-items: center; gap: 0.35rem; padding: 0.35rem 0.5rem; border-bottom: 1px solid var(--bs-border-color, #dee2e6); background: #f8f9fa; border-radius: 0.375rem 0.375rem 0 0; }
.simple-rich-toolbar .btn { font-weight: 700; }
.simple-rich-surface { min-height: 9.5rem; padding: 0.5rem 0.75rem; font-size: 0.875rem; line-height: 1.5; outline: none; white-space: pre-wrap; word-break: break-word; }
.simple-rich-surface:focus { box-shadow: inset 0 0 0 1px rgba(13, 110, 253, 0.35); }
.simple-rich-surface strong, .simple-rich-surface b { font-weight: 700; }
`;
        document.head.appendChild(style);
    }

    function storedToHtml(text) {
        const escaped = String(text || '')
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;');
        return escaped
            .replace(/&lt;(\/?)(?:strong|b)&gt;/gi, '<$1strong>')
            .replace(/\n/g, '<br>');
    }

    function htmlToStored(html) {
        const tmp = document.createElement('div');
        tmp.innerHTML = html || '';

        function walk(node) {
            if (node.nodeType === Node.TEXT_NODE) return node.nodeValue || '';
            if (node.nodeType !== Node.ELEMENT_NODE) return '';
            const tag = node.tagName.toLowerCase();
            const inner = Array.from(node.childNodes).map(walk).join('');
            if (tag === 'strong' || tag === 'b') return '<strong>' + inner + '</strong>';
            if (tag === 'br') return '\n';
            if (tag === 'div' || tag === 'p' || tag === 'li' || tag === 'tr') {
                return inner + '\n';
            }
            return inner;
        }

        return walk(tmp).replace(/\n{3,}/g, '\n\n').replace(/^\n+|\n+$/g, '');
    }

    function hookTextareaValue(textarea, onExternalSet) {
        const desc = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value');
        if (!desc || !desc.get || !desc.set) return { setSilent: (v) => { textarea.value = v; } };
        let applying = false;
        Object.defineProperty(textarea, 'value', {
            configurable: true,
            enumerable: true,
            get() { return desc.get.call(this); },
            set(v) {
                desc.set.call(this, v);
                if (!applying) onExternalSet(v);
            },
        });
        return {
            setSilent(v) {
                applying = true;
                desc.set.call(textarea, v);
                applying = false;
            },
        };
    }

    window.attachSimpleRichEditor = function (textarea) {
        if (!textarea || textarea.dataset.simpleRichAttached === '1') return textarea;
        textarea.dataset.simpleRichAttached = '1';

        const wrap = document.createElement('div');
        wrap.className = 'simple-rich-wrap';

        const toolbar = document.createElement('div');
        toolbar.className = 'simple-rich-toolbar';
        const boldBtn = document.createElement('button');
        boldBtn.type = 'button';
        boldBtn.className = 'btn btn-sm btn-outline-secondary';
        boldBtn.title = 'Bold (Ctrl+B)';
        boldBtn.innerHTML = '<i class="fas fa-bold me-1"></i>Bold';
        toolbar.appendChild(boldBtn);

        const surface = document.createElement('div');
        surface.className = 'simple-rich-surface';
        surface.contentEditable = 'true';
        surface.setAttribute('role', 'textbox');
        surface.setAttribute('aria-label', textarea.getAttribute('placeholder') || 'Text');

        const parent = textarea.parentNode;
        parent.insertBefore(wrap, textarea);
        wrap.appendChild(toolbar);
        wrap.appendChild(surface);
        wrap.appendChild(textarea);
        textarea.classList.add('d-none');

        const hooked = hookTextareaValue(textarea, function (value) {
            surface.innerHTML = storedToHtml(value);
        });

        function syncFromEditor() {
            hooked.setSilent(htmlToStored(surface.innerHTML));
        }

        surface.innerHTML = storedToHtml(textarea.value);
        surface.addEventListener('input', syncFromEditor);
        surface.addEventListener('blur', syncFromEditor);
        textarea.form?.addEventListener('submit', syncFromEditor);

        boldBtn.addEventListener('mousedown', function (event) {
            event.preventDefault();
        });
        boldBtn.addEventListener('click', function () {
            surface.focus();
            document.execCommand('bold', false, null);
            syncFromEditor();
        });

        textarea._setRichValue = function (value) {
            hooked.setSilent(value || '');
            surface.innerHTML = storedToHtml(value || '');
        };

        return textarea;
    };
})();
