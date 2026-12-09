(function () {
    if (window.initDocSignPads) return;

    function setupPad(wrap) {
        const canvas = wrap.querySelector('canvas');
        const hidden = wrap.querySelector('input[type="hidden"]');
        const slot = wrap.closest('.doc-sign-slot') || wrap;
        const clearBtn = slot.querySelector('[data-sign-clear]');
        if (!canvas || !hidden) return;

        if (wrap.__signPadReady) {
            if (wrap.__signPadResizeForce) wrap.__signPadResizeForce();
            return;
        }
        wrap.__signPadReady = true;

        const ctx = canvas.getContext('2d');
        let drawing = false;
        let dirty = false;
        let last = null;

        function sizeCanvas() {
            const pixelW = 480;
            const pixelH = 160;
            canvas.width = pixelW;
            canvas.height = pixelH;
            canvas.style.width = '100%';
            canvas.style.height = '110px';
            ctx.setTransform(1, 0, 0, 1, 0, 0);
            ctx.lineCap = 'round';
            ctx.lineJoin = 'round';
            ctx.strokeStyle = '#111';
            ctx.lineWidth = 3;
            dirty = false;
            hidden.value = '';
        }

        function point(event) {
            const rect = canvas.getBoundingClientRect();
            const src = event.touches && event.touches[0] ? event.touches[0] : event;
            return {
                x: (src.clientX - rect.left) * (canvas.width / Math.max(rect.width, 1)),
                y: (src.clientY - rect.top) * (canvas.height / Math.max(rect.height, 1)),
            };
        }

        function start(event) {
            event.preventDefault();
            drawing = true;
            last = point(event);
            if (canvas.setPointerCapture && event.pointerId != null) {
                canvas.setPointerCapture(event.pointerId);
            }
        }

        function move(event) {
            if (!drawing) return;
            event.preventDefault();
            const next = point(event);
            ctx.beginPath();
            ctx.moveTo(last.x, last.y);
            ctx.lineTo(next.x, next.y);
            ctx.stroke();
            last = next;
            dirty = true;
        }

        function end(event) {
            if (!drawing) return;
            event.preventDefault();
            drawing = false;
            last = null;
        }

        canvas.addEventListener('pointerdown', start);
        canvas.addEventListener('pointermove', move);
        canvas.addEventListener('pointerup', end);
        canvas.addEventListener('pointerleave', end);
        canvas.addEventListener('pointercancel', end);
        canvas.style.touchAction = 'none';

        if (clearBtn) {
            clearBtn.addEventListener('click', function () {
                ctx.clearRect(0, 0, canvas.width, canvas.height);
                dirty = false;
                hidden.value = '';
            });
        }

        const form = wrap.closest('form');
        if (form && !form.__docSignPadBound) {
            form.__docSignPadBound = true;
            form.addEventListener('submit', function (event) {
                let missingRequired = false;
                form.querySelectorAll('.doc-sign-pad').forEach(function (pad) {
                    const c = pad.querySelector('canvas');
                    const h = pad.querySelector('input[type="hidden"]');
                    if (!c || !h) return;
                    if (pad.__dirty) {
                        h.value = c.toDataURL('image/png');
                    }
                    if (pad.getAttribute('data-sign-required') === '1' && !h.value) {
                        missingRequired = true;
                    }
                });
                if (missingRequired) {
                    event.preventDefault();
                    if (window.toastr) {
                        toastr.error('Please sign in the box before continuing.');
                    } else {
                        alert('Please sign in the box before continuing.');
                    }
                }
            });
        }

        Object.defineProperty(wrap, '__dirty', {
            get: function () { return dirty; },
        });
        wrap.__signPadResizeForce = sizeCanvas;
        sizeCanvas();
    }

    function initDocSignPads(root) {
        (root || document).querySelectorAll('.doc-sign-pad').forEach(setupPad);
    }

    window.initDocSignPads = initDocSignPads;
    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', function () { initDocSignPads(document); });
    } else {
        initDocSignPads(document);
    }
    document.addEventListener('shown.bs.modal', function (e) {
        initDocSignPads(e.target);
    });
})();
