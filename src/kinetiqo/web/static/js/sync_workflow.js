(function (global) {
    'use strict';

    /**
     * Rebuild vertical flow connector arrows for serial workflow step lists.
     * Shared by Sync Options (interactive builder) and Sync (read-only view).
     *
     * @param {HTMLElement|null} activeContainer - Container holding active .sync-order-item cards.
     * @param {HTMLElement|null} [inactiveContainer] - Optional container of inactive cards to clear pins from.
     */
    function renderSyncWorkflowConnectors(activeContainer, inactiveContainer) {
        if (!activeContainer) return;

        const activeItems = Array.from(
            activeContainer.querySelectorAll('.sync-order-item[data-direction]')
        );
        const inactiveItems = inactiveContainer
            ? Array.from(inactiveContainer.querySelectorAll('.sync-order-item[data-direction]'))
            : [];

        for (const item of [...activeItems, ...inactiveItems]) {
            item.querySelectorAll('.sync-order-connector').forEach((connector) => connector.remove());
        }

        activeItems.forEach((item, index) => {
            if (index === 0) {
                const incoming = document.createElement('span');
                incoming.className = 'sync-order-connector sync-order-connector-in';
                incoming.setAttribute('aria-hidden', 'true');
                item.appendChild(incoming);
            }
            const outgoing = document.createElement('span');
            outgoing.className = 'sync-order-connector sync-order-connector-out';
            outgoing.setAttribute('aria-hidden', 'true');
            item.appendChild(outgoing);
        });

        activeContainer.classList.toggle('is-empty', activeItems.length === 0);
    }

    /**
     * Format step duration in milliseconds into a compact human-readable label.
     *
     * @param {number} elapsedMs
     * @returns {string}
     */
    function formatStepDuration(elapsedMs) {
        if (!Number.isFinite(elapsedMs) || elapsedMs < 0) return '';
        if (elapsedMs < 1000) return `${Math.round(elapsedMs)} ms`;
        const totalSec = elapsedMs / 1000;
        if (totalSec < 60) return `${totalSec.toFixed(1)} s`;
        const mins = Math.floor(totalSec / 60);
        const secs = Math.round(totalSec % 60);
        return `${mins}m ${secs}s`;
    }

    /**
     * Update live running highlight and completed duration labels on workflow step cards.
     *
     * @param {HTMLElement|null} container
     * @param {Object|null} stepStates - Map of stepKey -> { status: 'running'|'done'|'skipped', elapsed_ms: number }
     */
    function applySyncStepStates(container, stepStates) {
        if (!container) return;
        const states = (stepStates && typeof stepStates === 'object') ? stepStates : {};
        for (const card of container.querySelectorAll('.sync-order-item[data-direction]')) {
            const key = card.dataset.direction;
            const st = key ? states[key] : null;
            const status = st && st.status;
            card.classList.toggle('sync-step-running', status === 'running');
            card.classList.toggle('sync-step-done', status === 'done');

            const durEl = card.querySelector('.sync-step-duration');
            if (durEl) {
                if (status === 'done') {
                    durEl.textContent = formatStepDuration(Number(st.elapsed_ms));
                } else if (status === 'running') {
                    durEl.textContent = 'Running...';
                } else if (status === 'skipped') {
                    durEl.textContent = 'Skipped';
                } else {
                    durEl.textContent = '';
                }
            }
        }
    }

    /**
     * Bind and persist per-step workflow options and Sync-screen step levers
     * (saved directly to user profile) across Sync Options and Sync pages,
     * locking all controls during active syncs.
     *
     * @param {Object} opts
     * @param {HTMLElement|null} opts.container - Root container holding controls.
     * @param {HTMLElement|null} [opts.statusEl] - Optional status indicator element for Saved / Error feedback.
     * @param {boolean} [opts.isSyncRunning=false] - Whether a sync job is currently active.
     * @param {function(Object):void} [opts.onSaved] - Callback invoked with updated payload from server.
     */
    function initWorkflowStepOptions(opts) {
        const container = opts && opts.container;
        const statusEl = (opts && opts.statusEl) || null;
        const onSaved = (opts && typeof opts.onSaved === 'function') ? opts.onSaved : null;
        let syncRunning = Boolean(opts && opts.isSyncRunning);
        let statusTimer = null;

        function getCsrfToken() {
            const meta = document.querySelector('meta[name="csrf-token"]');
            if (meta && meta.content) return meta.content;
            const input = document.getElementById('syncCsrfToken') || document.querySelector('input[name="csrf_token"]');
            return (input && input.value) ? input.value : '';
        }

        function showStatus(text, isError) {
            if (!statusEl) return;
            statusEl.textContent = text;
            statusEl.className = isError
                ? 'text-xs font-medium text-red-600 dark:text-red-400 opacity-100 transition-opacity duration-300'
                : 'text-xs font-medium text-green-600 dark:text-green-400 opacity-100 transition-opacity duration-300';
            if (statusTimer) clearTimeout(statusTimer);
            statusTimer = setTimeout(() => {
                statusEl.classList.remove('opacity-100');
                statusEl.classList.add('opacity-0');
            }, isError ? 4000 : 2500);
        }

        function getOptionInputs() {
            if (!container) return [];
            return Array.from(container.querySelectorAll('.sync-step-option-input[data-step-option]'));
        }

        function getLeverInputs() {
            if (!container) return [];
            return Array.from(container.querySelectorAll('.sync-lever-input[data-step-toggle]'));
        }

        function updateDisabledStates() {
            const leverStates = {};
            for (const lever of getLeverInputs()) {
                const stepKey = lever.dataset.stepToggle;
                if (stepKey) {
                    leverStates[stepKey] = Boolean(lever.checked);
                }
                lever.disabled = syncRunning;
                const card = lever.closest('.sync-order-item[data-direction]');
                if (card) {
                    card.classList.toggle('sync-step-disabled', !lever.checked);
                }
            }
            for (const input of getOptionInputs()) {
                const stepCapable = input.dataset.stepEnabled !== 'false';
                const path = input.dataset.stepOption || '';
                const stepKey = path.split('.')[0];
                const leverOn = (stepKey in leverStates) ? leverStates[stepKey] : true;
                const shouldDisable = syncRunning || !stepCapable || !leverOn;
                input.disabled = shouldDisable;
                const label = input.closest('label');
                if (label) {
                    label.classList.toggle('opacity-50', shouldDisable);
                    label.classList.toggle('cursor-not-allowed', shouldDisable);
                    label.classList.toggle('cursor-pointer', !shouldDisable);
                }
            }
        }

        function readStepOptionsPayload() {
            const payload = {
                add_weather_info: {},
                run_agent: {},
            };
            for (const input of getOptionInputs()) {
                const path = input.dataset.stepOption || '';
                const parts = path.split('.');
                if (parts.length === 2 && payload[parts[0]]) {
                    payload[parts[0]][parts[1]] = Boolean(input.checked);
                }
            }
            const levers = getLeverInputs();
            if (levers.length > 0) {
                payload.step_enabled = {};
                for (const lever of levers) {
                    const key = lever.dataset.stepToggle;
                    if (key) {
                        payload.step_enabled[key] = Boolean(lever.checked);
                    }
                }
            }
            return payload;
        }

        function applyStepOptions(stepOptions, stepEnabled) {
            if (stepOptions && typeof stepOptions === 'object') {
                for (const input of getOptionInputs()) {
                    const path = input.dataset.stepOption || '';
                    const parts = path.split('.');
                    if (parts.length === 2 && stepOptions[parts[0]] && parts[1] in stepOptions[parts[0]]) {
                        input.checked = Boolean(stepOptions[parts[0]][parts[1]]);
                    }
                }
            }
            if (stepEnabled && typeof stepEnabled === 'object') {
                for (const lever of getLeverInputs()) {
                    const key = lever.dataset.stepToggle;
                    if (key && key in stepEnabled) {
                        lever.checked = Boolean(stepEnabled[key]);
                    }
                }
            }
            updateDisabledStates();
        }

        function setStepCapable(stepKey, capable) {
            for (const input of getOptionInputs()) {
                const path = input.dataset.stepOption || '';
                if (path.startsWith(stepKey + '.')) {
                    input.dataset.stepEnabled = capable ? 'true' : 'false';
                }
            }
            updateDisabledStates();
        }

        function setSyncRunning(running) {
            syncRunning = Boolean(running);
            updateDisabledStates();
        }

        if (container && container.dataset.stepOptionsBound !== '1') {
            container.dataset.stepOptionsBound = '1';

            // Prevent clicks inside step-option controls or levers from initiating Sortable card drags
            for (const evtName of ['pointerdown', 'mousedown']) {
                container.addEventListener(evtName, (ev) => {
                    if (ev.target && ev.target.closest('.sync-step-options, .sync-lever')) {
                        ev.stopPropagation();
                    }
                });
            }

            container.addEventListener('change', async (ev) => {
                const target = ev.target;
                const isOption = target && target.classList && target.classList.contains('sync-step-option-input');
                const isLever = target && target.classList && target.classList.contains('sync-lever-input');
                if (!isOption && !isLever) {
                    return;
                }
                const prevChecked = !target.checked;
                if (syncRunning) {
                    target.checked = prevChecked;
                    updateDisabledStates();
                    showStatus('Read-only while sync is running.', true);
                    return;
                }
                updateDisabledStates();
                const payload = readStepOptionsPayload();
                const headers = { 'Content-Type': 'application/json' };
                const token = getCsrfToken();
                if (token) {
                    headers['X-CSRFToken'] = token;
                    headers['X-CSRF-Token'] = token;
                }
                try {
                    const res = await fetch('/api/sync-options/step-options', {
                        method: 'PUT',
                        headers,
                        credentials: 'same-origin',
                        body: JSON.stringify(payload),
                    });
                    const data = await res.json().catch(() => ({}));
                    if (!res.ok) {
                        target.checked = prevChecked;
                        if (res.status === 409) {
                            setSyncRunning(true);
                        } else {
                            updateDisabledStates();
                        }
                        showStatus(data.error || 'Could not save step option.', true);
                        return;
                    }
                    if (data && data.settings) {
                        applyStepOptions(data.settings.step_options, data.settings.step_enabled);
                    }
                    if (onSaved) {
                        onSaved(data);
                    }
                    showStatus('Saved ✓', false);
                } catch (err) {
                    target.checked = prevChecked;
                    updateDisabledStates();
                    showStatus('Failed to save step option.', true);
                }
            });
        }

        updateDisabledStates();

        return {
            setSyncRunning,
            setStepCapable,
            applyStepOptions,
            readStepOptionsPayload,
        };
    }

    global.kinetiqoRenderSyncWorkflowConnectors = renderSyncWorkflowConnectors;
    global.kinetiqoInitWorkflowStepOptions = initWorkflowStepOptions;
    global.kinetiqoApplySyncStepStates = applySyncStepStates;
})(window);
