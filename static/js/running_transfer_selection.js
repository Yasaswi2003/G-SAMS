(() => {
    const dialog = document.querySelector('#running-transfer');
    if (!dialog) return;

    const form = dialog.querySelector('form');
    const field = name => form.elements.namedItem(name);
    const timetable = document.querySelector('[data-rt-timetable]');
    const toolbars = [...document.querySelectorAll('[data-rt-toolbar]')];
    const classroomPicker = !timetable && toolbars.length > 0;
    let pickerStarted = false;
    const starts = [...document.querySelectorAll('[data-running-transfer]')];
    const inputs = [...document.querySelectorAll('[data-rt-period]')];
    const dayControls = [...document.querySelectorAll('[data-rt-day]')];
    const search = document.querySelector('[data-rt-faculty]');
    const filter = document.querySelector('[data-rt-filter]');
    const all = document.querySelector('[data-rt-all]');
    const rangeToggle = document.querySelector('[data-rt-range-toggle]');
    const rangeControls = document.getElementById('rt-range-controls');
    const rangeFrom = document.querySelector('[data-rt-range-from]');
    const rangeTo = document.querySelector('[data-rt-range-to]');
    const rangeStatus = document.querySelector('[data-rt-range-status]');
    const rangeDate = new Intl.DateTimeFormat('en-IN', {dateStyle: 'medium', timeZone: 'UTC'});
    const scheduleDate = new Intl.DateTimeFormat('en-IN', {
        weekday: 'short', day: '2-digit', month: 'short', year: 'numeric', timeZone: 'UTC',
    });
    const notice = document.querySelector('[data-rt-notice]');
    const draftKey = 'classroom-transfer-selection';
    const hostingFrame = window.frameElement?.closest('#cuTimetableModal');
    let state = {active: false, selected: [], faculty: '', filter: false};
    let preview;
    let scheduleRequest;
    let validated;
    let validatedSelection;
    let validatedRoom;
    let requestPending = false;
    let saving = false;
    let rangeRows = [];
    let rangeReady = false;
    let rangeRequest;
    const loading = dialog.querySelector('[data-rt-loading]');
    const submit = form.querySelector('button[type="submit"]');
    const submitLoader = submit.querySelector('[data-rt-submit-loader]');
    const submitStatus = form.querySelector('[data-rt-submit-status]');
    const preparing = document.querySelector('[data-rt-preparing]');
    function setSubmissionLoading(active) {
        submitLoader.hidden = !active;
        submit.toggleAttribute('aria-busy', active);
        submitStatus.textContent = active ? 'Checking classroom availability' : '';
    }
    function setLoading(active) {
        loading.hidden = !active;
        form.hidden = active;
    }

    function restore() {
        try {
            const saved = JSON.parse(sessionStorage.getItem(draftKey));
            if (saved && Array.isArray(saved.selected)) {
                if (saved.range && !Array.isArray(saved.range.excluded)) {
                    saved.selected = saved.range.prior || [];
                    delete saved.range;
                }
                state = saved;
            }
        } catch { /* Selection is also kept in the current document. */ }
    }

    function publish() {
        try { sessionStorage.setItem(draftKey, JSON.stringify(state)); }
        catch { /* Selection is also kept in the current document. */ }
        synchronize();
        const frame = document.querySelector('#cuTimetableModal iframe');
        for (const target of [hostingFrame && window.parent, frame?.contentWindow]) {
            if (target) target.dispatchEvent(new CustomEvent('room-transfer:selection', {detail: state}));
        }
    }

    function navigatePicker(active) {
        const url = new URL(location.href);
        if (active) url.searchParams.set('transfer', 'running');
        else url.searchParams.delete('transfer');
        if (!active) {
            location.assign(url);
            return;
        }
        if (!preparing.hidden) return;
        preparing.hidden = false;
        requestAnimationFrame(() => requestAnimationFrame(() => location.assign(url)));
    }

    function cancel() {
        if (saving) return;
        rangeRequest?.abort();
        if (dialog.open) dialog.close();
        pickerStarted = false;
        state = {active: false, selected: [], faculty: '', filter: false};
        publish();
        if (timetable) navigatePicker(false);
        else if (classroomPicker) document.querySelector('[data-timetable-room]:not([hidden])')?.focus();
        else starts[0]?.closest('details')?.querySelector('summary')?.focus();
    }

    function report(text, target = notice) {
        target.textContent = text;
        target.hidden = !text;
    }

    const dateOf = input => input.dataset.rtPeriod.split(':', 1)[0];
    const cardOf = input => input.closest('label').nextElementSibling;
    const normalized = value => value.toLowerCase().trim().replace(/\s+/g, ' ');
    const facultyMatches = (name, id) => {
        const query = normalized(state.faculty);
        return Boolean(query && [name, id].some(value => value && normalized(value).includes(query)));
    };
    const match = input => {
        const card = cardOf(input);
        return facultyMatches(card.dataset.teacher, card.dataset.teacherId);
    };
    const canPickFaculty = input => !normalized(state.faculty) || match(input);

    function available(date = '') {
        const allowed = state.range ? new Set(matchingRangeRows().map(period => period.key)) : null;
        return inputs.filter(input => (!date || dateOf(input) === date)
            && (!allowed || allowed.has(input.dataset.rtPeriod)) && canPickFaculty(input));
    }

    function toggleGroup(candidates, checked) {
        if (!timetable) return;
        if (state.range) {
            if (rangeReady) changeRangeSelection(candidates.map(input => input.dataset.rtPeriod), checked);
            return;
        }
        const campus = timetable.dataset.rtCampus;
        if (checked && state.selected.some(item => item.campus !== campus)) {
            report('Choose periods from the same campus.');
            synchronize();
            return;
        }
        const selected = new Map(state.selected.map(item => [item.key, item]));
        for (const input of candidates) {
            const key = input.dataset.rtPeriod;
            if (checked) selected.set(key, {key, room: timetable.dataset.rtRoom, campus});
            else selected.delete(key);
        }
        state.selected = [...selected.values()];
        report('');
        publish();
    }

    function updateBatch(input, candidates, keys) {
        const count = candidates.filter(item => keys.has(item.dataset.rtPeriod)).length;
        input.checked = Boolean(count && count === candidates.length);
        input.indeterminate = Boolean(count && !input.checked);
        input.closest('label').hidden = !state.active || !candidates.length;
        input.closest('th')?.classList.toggle('cm-day-selected', state.active && input.checked);
    }

    function matchingRangeRows() {
        return rangeRows.filter(period => state.range?.reference || !normalized(state.faculty) || facultyMatches(period.faculty, period.employee_id));
    }

    function applyRangeSelection() {
        const excluded = new Set(state.range.excluded);
        state.selected = matchingRangeRows().filter(period => !excluded.has(period.key))
            .map(period => ({key: period.key, room: period.room, campus: state.range.campus}));
        publish();
    }

    function changeRangeSelection(keys, checked) {
        const excluded = new Set(state.range.excluded);
        for (const key of keys) {
            if (checked) excluded.delete(key);
            else excluded.add(key);
        }
        state.range.excluded = [...excluded];
        applyRangeSelection();
    }

    function synchronizeRange() {
        if (!rangeToggle) return;
        const active = Boolean(state.active && state.range);
        rangeToggle.setAttribute('aria-expanded', String(active));
        rangeToggle.textContent = active ? 'Clear Date Range' : 'Custom Date Range';
        rangeControls.hidden = !active;
        document.querySelector('[data-rt-all-text]').textContent = active ? 'Select all in range' : 'Select all this week';
        if (!active) return;
        rangeFrom.value = state.range.from;
        rangeTo.value = state.range.to;
        const rows = matchingRangeRows();
        if (rangeReady) rangeStatus.textContent = rows.length
            ? `Room ${state.range.roomCode}` : 'No matching booked periods were found.';
    }

    async function loadRange({reset = false} = {}) {
        rangeRequest?.abort();
        rangeRows = [];
        rangeReady = false;
        if (!state.range) return;
        const range = state.range;
        range.ready = false;
        if (reset) range.excluded = [];
        publish();
        const today = new Intl.DateTimeFormat('sv-SE', {
            timeZone: rangeControls.dataset.timezone, year: 'numeric', month: '2-digit', day: '2-digit',
        }).format(new Date());
        rangeFrom.min = today;
        rangeTo.min = range.from > today ? range.from : today;
        if ([range.from, range.to].some(value => value && value < today)) {
            rangeStatus.textContent = 'Past dates cannot be selected for a classroom transfer. Please choose today or a future date.';
            return;
        }
        if (!range.from || !range.to) {
            rangeStatus.textContent = 'Enter both dates to load the timetable.';
            return;
        }
        if (range.to < range.from) {
            rangeStatus.textContent = 'The end date cannot be earlier than the start date.';
            return;
        }
        if (!rangeFrom.checkValidity() || !rangeTo.checkValidity()) {
            rangeStatus.textContent = 'Please select a valid date range.';
            return;
        }
        const controller = new AbortController();
        rangeRequest = controller;
        rangeStatus.textContent = 'Loading booked periods…';
        try {
            const result = await request('range_periods', [], {
                from_room: range.room, reference: range.reference, start_date: range.from, end_date: range.to,
                weekends: document.querySelector('#cuToggleWeekends')?.checked === true,
                after_hours: document.getElementById('cuSchedulePeriod')?.value === '1',
            }, controller.signal);
            if (controller.signal.aborted || !state.active || !state.range) return;
            rangeRows = result.periods;
            rangeReady = true;
            state.range.ready = true;
            state.range.campus = result.campus;
            state.range.roomCode = result.room_code;
            applyRangeSelection();
            if (!rangeRows.length) {
                rangeStatus.textContent = range.reference
                    ? 'The selected class does not occur in this range. Clear Date Range and deselect it to include other booked classes.'
                    : 'This room has no selectable booked periods in the range with the current timetable filters.';
            }
        } catch (error) {
            if (error.name !== 'AbortError') rangeStatus.textContent = error.message;
        }
    }

    function synchronize() {
        const keys = new Set(state.selected.map(item => item.key));
        const rooms = new Set(state.selected.map(item => item.room));
        const days = new Set(state.selected.map(item => item.key.split(':', 1)[0]));
        document.documentElement.toggleAttribute('data-rt-active', state.active);
        for (const start of starts) start.setAttribute('aria-expanded', String(state.active));
        for (const bar of toolbars) {
            bar.hidden = !state.active || (classroomPicker && !pickerStarted && keys.size === 0);
            const rangeLabel = !timetable && state.range?.from && state.range?.to
                ? `${rangeDate.format(new Date(state.range.from))} – ${rangeDate.format(new Date(state.range.to))}` : '';
            bar.querySelector('[data-rt-count]').textContent = keys.size ? [
                `${keys.size} period${keys.size === 1 ? '' : 's'} selected`,
                `${days.size} date${days.size === 1 ? '' : 's'}`,
                `${rooms.size} room${rooms.size === 1 ? '' : 's'}`,
                rangeLabel,
            ].filter(Boolean).join(' · ') : '';
            bar.querySelector('[data-rt-proceed]').disabled = !keys.size || requestPending
                || Boolean(state.range && !state.range.ready);
        }
        for (const room of document.querySelectorAll('a[data-timetable-room]')) {
            const key = new URL(room.href).searchParams.get('room');
            room.classList.toggle('rt-room-selected', state.active && rooms.has(key));
        }
        if (!timetable) return;
        if (search.value !== state.faculty) search.value = state.faculty;
        filter.checked = state.filter;
        filter.disabled = !normalized(state.faculty);
        synchronizeRange();
        const eligibleRangeKeys = state.range && rangeReady ? new Set(matchingRangeRows().map(period => period.key)) : null;
        for (const input of inputs) {
            const chosen = state.active && keys.has(input.dataset.rtPeriod);
            const label = input.closest('label');
            const eligible = !eligibleRangeKeys || eligibleRangeKeys.has(input.dataset.rtPeriod);
            const visible = state.active && eligible && canPickFaculty(input);
            input.checked = chosen;
            input.disabled = Boolean(state.range && !rangeReady);
            label.hidden = !visible;
            label.classList.toggle('rt-period-selected', visible && chosen);
        }
        for (const card of timetable.querySelectorAll('.cu-slot-booked')) {
            const input = card.previousElementSibling?.querySelector('[data-rt-period]');
            card.classList.toggle('rt-filtered', state.active && state.filter
                && (!input || !match(input) || (eligibleRangeKeys && !eligibleRangeKeys.has(input.dataset.rtPeriod))));
        }
        for (const control of dayControls) updateBatch(control, available(control.dataset.rtDay), keys);
        if (state.range) {
            const availableKeys = eligibleRangeKeys || new Set();
            const count = [...availableKeys].filter(key => keys.has(key)).length;
            all.checked = Boolean(count && count === availableKeys.size);
            all.indeterminate = Boolean(count && !all.checked);
            all.closest('label').hidden = !availableKeys.size;
        } else updateBatch(all, available(), keys);
    }

    async function request(action, selected, extra = {}, signal) {
        const url = new URL(dialog.dataset.endpoint, location.origin);
        url.searchParams.set('selection', '1');
        const response = await fetch(url, {
            method: 'POST',
            headers: {'Content-Type': 'application/json', 'X-CSRFToken': field('csrfmiddlewaretoken').value},
            body: JSON.stringify({
                action, flow: 'timetable', selected, range_selection: Boolean(state.range),
                from_room: state.range?.room, ...extra,
            }),
            signal: action === 'save' ? undefined
                : signal ? AbortSignal.any([signal, AbortSignal.timeout(30000)]) : AbortSignal.timeout(30000),
        });
        let data;
        try { data = await response.json(); }
        catch { throw new Error('The server did not return classroom availability. Refresh and try again.'); }
        if (!response.ok) {
            const error = new Error(data.error || 'Room Transfer could not be loaded.');
            error.validationIssues = data.validation_issues;
            throw error;
        }
        return data;
    }

    function options(select, placeholder, entries) {
        select.replaceChildren(new Option(placeholder, ''), ...entries.map(([key, label]) => new Option(label, key)));
    }

    function filterDestinations() {
        if (!preview) return;
        const requestedBuilding = field('building').value;
        const floor = field('floor').value;
        const room = field('room').value;
        const count = field('student_count').valueAsNumber || 0;
        const available = preview.rooms.filter(item => item.capacity === null || item.capacity >= count);
        const availableBuildings = new Set(available.map(item => item.building));
        const buildings = preview.buildings.filter(item => availableBuildings.has(item.key));
        options(field('building'), 'All buildings', buildings.map(item => [item.key, item.label]));
        const building = availableBuildings.has(requestedBuilding) ? requestedBuilding : '';
        field('building').value = building;
        const inBuilding = available.filter(item => !building || building === item.building);
        const floors = [...new Set(inBuilding.map(item => item.floor))].sort();
        options(field('floor'), 'All floors', floors.map(value => [value, value]));
        const selectedFloor = floors.includes(floor) ? floor : '';
        field('floor').value = selectedFloor;
        const matching = inBuilding.filter(item => !selectedFloor || item.floor === selectedFloor);
        const placeholder = matching.length ? 'Choose a classroom' : 'No available classrooms';
        options(field('room'), placeholder, matching.map(item => [item.key, [
            `Room ${item.code}${item.category ? ` (${item.category})` : ''}`,
            building ? '' : item.building_label,
            field('floor').value ? '' : `Floor ${item.floor}`,
            item.capacity === null ? 'Capacity not recorded' : `Capacity ${item.capacity}`,
        ].filter(Boolean).join(' · ')]));
        field('room').disabled = !matching.length;
        if (matching.some(item => item.key === room)) field('room').value = room;
        const status = dialog.querySelector('[data-rt-room-filter-status]');
        if (matching.length) {
            report('', status);
            return;
        }
        const scope = selectedFloor ? `on Floor ${selectedFloor}` : building ? 'in this building' : 'on this campus';
        report(`No available classrooms ${scope} for the selected periods.`, status);
    }

    function availabilityError(error) {
        return error.name === 'TimeoutError' ? 'Availability checking timed out. Try again.' : error.message;
    }

    const formError = dialog.querySelector('[data-rt-error]');
    const conflictDetails = dialog.querySelector('[data-rt-conflict-details]');

    function reportFormWarning(message = '', issues = {}) {
        const summaries = [];
        const details = [];
        for (const [kind, issue] of Object.entries(issues)) {
            const [summary, ...lines] = issue.split('\n');
            if (kind === 'class') {
                const times = new Set(lines.map(line => line.match(/, (\d{2}:\d{2}–\d{2}:\d{2}):/)?.[1]).filter(Boolean));
                summaries.push(times.size === 1 ? `This class already has another subject at ${[...times][0]}.` : summary);
            } else {
                summaries.push(summary);
            }
            details.push(...lines);
        }
        report(summaries.join(' ') || message, formError);
        conflictDetails.open = false;
        conflictDetails.hidden = !details.length;
        conflictDetails.querySelector('p').textContent = details.join('\n');
    }

    const roomFields = dialog.querySelector('[data-rt-room-fields]');
    const progress = document.querySelector('[data-rt-progress]');
    let savedTimings = {};
    let editingPeriod;
    let sourcePeriods = [];
    let sourcePage = 0;
    const sourcePageSize = 3;
    const sourcePages = dialog.querySelector('[data-rt-source-pages]');
    const sourcePageButtons = sourcePages.querySelectorAll('[data-rt-page-action]');
    const sourceCurrentPage = sourcePages.querySelector('[data-rt-current-page]');
    const sourcePageTotal = sourcePages.querySelector('[data-rt-page-total]');
    const clockLabel = value => value.length === 8 && value.endsWith(':00') ? value.slice(0, 5) : value;

    function periodTime(period) {
        const date = scheduleDate.format(new Date(period.date));
        return `${date} · ${clockLabel(period.start)}–${clockLabel(period.end)}`;
    }

    function durationInSeconds(start, end) {
        const seconds = value => value.split(':').reduce((total, part) => total * 60 + Number(part), 0)
            * (value.length === 5 ? 60 : 1);
        return seconds(end) - seconds(start);
    }

    function describeDuration(seconds) {
        return [[Math.floor(seconds / 3600), 'hour'], [Math.floor(seconds / 60) % 60, 'minute'], [seconds % 60, 'second']]
            .filter(([value]) => value > 0)
            .map(([value, unit]) => `${value} ${unit}${value === 1 ? '' : 's'}`).join(' ');
    }

    function destinationTimeOptions(timings = savedTimings) {
        return Object.keys(timings).length ? {
            period_times: timings,
            after_hours: document.getElementById('cuSchedulePeriod')?.value === '1',
        } : {};
    }

    function renderSource(periods) {
        sourcePeriods = periods;
        const dates = new Set(periods.map(period => period.date)).size;
        const rooms = new Set(periods.map(period => period.room)).size;
        dialog.querySelector('[data-rt-source-count]').textContent =
            `${periods.length} selected · ${dates} date${dates === 1 ? '' : 's'} · ${rooms} room${rooms === 1 ? '' : 's'}`;
        renderSourcePage(sourcePage);
    }

    function renderSourcePage(page) {
        const pageCount = Math.ceil(sourcePeriods.length / sourcePageSize);
        sourcePage = Math.max(0, Math.min(page, pageCount - 1));
        const offset = sourcePage * sourcePageSize;
        const source = dialog.querySelector('[data-rt-source]');
        source.replaceChildren();
        const periods = sourcePeriods.slice(offset, offset + sourcePageSize);
        for (const period of periods) {
            const row = source.insertRow();
            for (const value of [
                scheduleDate.format(new Date(period.date)),
                period.location,
                [period.subject_code, period.subject, period.class_label].filter(Boolean).join(' · '),
                [period.faculty, period.employee_id].filter(Boolean).join(' · '),
            ]) {
                const label = document.createElement('span');
                label.className = 'rt-source-label';
                label.textContent = label.title = value;
                row.insertCell().append(label);
            }
            renderTimeCell(row.insertCell(), period);
        }
        for (let index = periods.length; index < sourcePageSize; index++) {
            const row = source.insertRow();
            row.className = 'rt-source-placeholder';
            row.setAttribute('aria-hidden', 'true');
            row.insertCell().colSpan = 5;
        }
        sourcePages.hidden = pageCount < 2;
        sourceCurrentPage.textContent = sourcePage + 1;
        sourcePageTotal.textContent = pageCount;
        setSourcePagesDisabled(Boolean(editingPeriod));
    }

    function sourcePageTargets() {
        const last = Math.max(0, Math.ceil(sourcePeriods.length / sourcePageSize) - 1);
        return {first: 0, previous: Math.max(0, sourcePage - 1), next: Math.min(last, sourcePage + 1), last};
    }

    function setSourcePagesDisabled(disabled) {
        const targets = sourcePageTargets();
        for (const button of sourcePageButtons) {
            button.disabled = disabled || targets[button.dataset.rtPageAction] === sourcePage;
        }
    }

    for (const button of sourcePageButtons) {
        button.addEventListener('click', () => renderSourcePage(sourcePageTargets()[button.dataset.rtPageAction]));
    }

    function scheduleTimeLine(period, prefix = '') {
        const time = document.createElement('span');
        time.textContent = `${prefix}${clockLabel(period.start)}–${clockLabel(period.end)}`;
        time.className = 'rt-source-time';
        time.title = time.textContent;
        return time;
    }

    function renderTimeCell(cell, period, edited = savedTimings[period.key], checking = false) {
        const line = document.createElement('div');
        line.className = 'rt-source-time-line';
        line.append(scheduleTimeLine(period));
        const edit = document.createElement('button');
        edit.type = 'button';
        edit.dataset.rtInlineEdit = period.key;
        edit.className = 'rt-inline-edit';
        edit.title = 'Edit time';
        const icon = document.createElement('i');
        icon.className = checking ? 'rt-spinner' : 'bx bx-pencil';
        icon.setAttribute('aria-hidden', 'true');
        edit.append(icon);
        edit.disabled = Boolean(editingPeriod);
        edit.setAttribute('aria-label', `Edit time for ${period.subject_code || period.subject}, ${periodTime(period)}`);
        edit.addEventListener('click', () => openTimeEditor(cell, period));
        line.append(edit);
        cell.replaceChildren(line);
        if (edited) cell.append(scheduleTimeLine(edited, 'New: '));
        if (checking) {
            edit.title = 'Checking edited time';
            const status = document.createElement('span');
            status.className = 'rt-source-time';
            status.setAttribute('role', 'status');
            status.textContent = 'Checking time…';
            cell.append(status);
        }
    }

    function openTimeEditor(cell, period) {
        if (editingPeriod) return;
        editingPeriod = period.key;
        setSourcePagesDisabled(true);
        invalidatePendingValidation();
        roomFields.disabled = true;
        const editor = document.createElement('div');
        editor.className = 'rt-inline-time-editor';
        const effective = savedTimings[period.key] || period;
        for (const [name, title] of [['start', 'Start Time'], ['end', 'End Time']]) {
            const label = document.createElement('label');
            label.textContent = title;
            const input = document.createElement('input');
            input.type = 'time';
            input.step = '1';
            input.value = effective[name];
            label.append(input);
            editor.append(label);
        }
        const originalDuration = durationInSeconds(period.start, period.end);
        const duration = document.createElement('small');
        duration.textContent = 'Maximum: ' + describeDuration(originalDuration);
        const error = document.createElement('small');
        error.className = 'rt-status-conflict';
        error.setAttribute('role', 'alert');
        error.hidden = true;
        const actions = document.createElement('div');
        actions.className = 'rt-inline-time-actions';
        const save = document.createElement('button');
        const cancel = document.createElement('button');
        save.type = cancel.type = 'button';
        save.textContent = 'Save';
        cancel.textContent = 'Cancel';
        actions.append(save, cancel);
        editor.append(duration, error, actions);
        const originalTime = scheduleTimeLine(period, 'Original: ');
        cell.replaceChildren(originalTime, editor);
        const [start, end] = editor.querySelectorAll('input');
        start.focus();
        for (const button of dialog.querySelectorAll('[data-rt-inline-edit]')) button.disabled = true;
        save.addEventListener('click', async () => {
            const editedDuration = durationInSeconds(start.value, end.value);
            if (!start.value || !end.value || editedDuration <= 0 || editedDuration > originalDuration) {
                report(editedDuration > originalDuration ? 'The edited time exceeds the original duration.'
                    : 'Enter an end time later than the start time.', error);
                (start.value ? end : start).focus();
                return;
            }
            const draft = {...savedTimings};
            if (durationInSeconds(period.start, start.value) || durationInSeconds(period.end, end.value)) {
                draft[period.key] = {start: start.value, end: end.value};
            } else delete draft[period.key];
            report('', error);
            renderTimeCell(cell, period, draft[period.key] ?? null, true);
            const failure = await loadDestinations(false, true, draft);
            if (failure && editingPeriod === period.key && dialog.open) {
                cell.replaceChildren(originalTime, editor);
                report(failure, error);
                start.focus();
            } else if (!editingPeriod && dialog.open) {
                renderTimeCell(cell, period);
                setSourcePagesDisabled(false);
                for (const button of dialog.querySelectorAll('[data-rt-inline-edit]')) button.disabled = false;
                focusPeriodEdit(period.key);
            }
        });
        cancel.addEventListener('click', async () => {
            editingPeriod = undefined;
            setSourcePagesDisabled(false);
            renderTimeCell(cell, period);
            for (const button of dialog.querySelectorAll('[data-rt-inline-edit]')) button.disabled = false;
            focusPeriodEdit(period.key);
            await loadDestinations(false, true);
        });
    }

    function focusPeriodEdit(key) {
        [...dialog.querySelectorAll('[data-rt-inline-edit]')].find(button => button.dataset.rtInlineEdit === key)?.focus();
    }

    function invalidate() {
        validated = undefined;
        validatedSelection = undefined;
        validatedRoom = undefined;
        submit.disabled = true;
    }

    function scheduleSummary(schedule = {}) {
        const list = document.createElement('ul');
        list.className = 'rt-schedule-lines';
        for (const period of sourcePeriods) {
            const item = document.createElement('li');
            const icon = document.createElement('i');
            icon.className = 'bx bx-calendar';
            icon.setAttribute('aria-hidden', 'true');
            const label = document.createElement('span');
            label.textContent = [period.subject_code || period.subject, periodTime(schedule[period.key] || period)].filter(Boolean).join(' · ');
            item.append(icon, label);
            list.append(item);
        }
        return list;
    }

    function invalidatePendingValidation() {
        scheduleRequest?.abort();
        scheduleRequest = undefined;
        setSubmissionLoading(false);
        invalidate();
    }

    function populateDestinations(result) {
        preview = result;
        filterDestinations();
        reportFormWarning(result.schedule_warning || (result.rooms.length ? '' : 'No classroom is available for all selected periods.'));
    }

    async function validateRoom() {
        if (editingPeriod) return;
        const room = field('room').value;
        invalidatePendingValidation();
        if (!room && preview?.rooms.length) reportFormWarning('', preview.validation_issues);
        if (!room || !preview) return;
        const timeOptions = destinationTimeOptions();
        const controller = new AbortController();
        scheduleRequest = controller;
        setSubmissionLoading(true);
        const details = {
            room, student_count: field('student_count').valueAsNumber,
            destination_campus: field('destination_campus').value, keep_schedule: true, ...timeOptions,
        };
        reportFormWarning();
        try {
            const selection = state.selected;
            await request('validate_destination', selection, details, controller.signal);
            if (controller.signal.aborted || selection !== state.selected) return;
            validated = details;
            validatedSelection = selection;
            validatedRoom = preview.rooms.find(item => item.key === room);
            submit.disabled = false;
        } catch (error) {
            if (!controller.signal.aborted) {
                reportFormWarning(availabilityError(error), error.validationIssues);
            }
        } finally {
            if (scheduleRequest === controller) {
                scheduleRequest = undefined;
                setSubmissionLoading(false);
            }
        }
    }

    async function loadDestinations(initial = false, preserveFilters = false, draft = null) {
        const previousRoom = preserveFilters ? field('room').value : '';
        if (!preserveFilters) {
            options(field('building'), 'All buildings', []);
            options(field('floor'), 'All floors', []);
            options(field('room'), 'Choose a classroom', []);
        }
        const timeOptions = destinationTimeOptions(draft ?? savedTimings);
        invalidatePendingValidation();
        preview = undefined;
        field('room').disabled = true;
        report('', dialog.querySelector('[data-rt-room-filter-status]'));
        reportFormWarning();
        if (initial) {
            setLoading(true);
        } else {
            setSubmissionLoading(true);
        }
        if (!preserveFilters) {
            roomFields.disabled = true;
        }
        if (initial) dialog.showModal();
        const minimumLoadingTime = initial ? new Promise(resolve => setTimeout(resolve, 350)) : Promise.resolve();
        const controller = new AbortController();
        scheduleRequest = controller;
        const selected = state.selected;
        try {
            const result = await request('preview', selected, {
                keep_schedule: true, destination_campus: initial ? '' : field('destination_campus').value, ...timeOptions,
            }, controller.signal);
            if (controller.signal.aborted || selected !== state.selected || !dialog.open) return;
            if (draft !== null) {
                savedTimings = draft;
                editingPeriod = undefined;
            }
            options(field('destination_campus'), 'Choose a campus', result.campuses.map(campus => [campus, campus]));
            field('destination_campus').value = result.campus;
            dialog.querySelector('[data-rt-headcount]').hidden = !result.needs_count;
            field('student_count').required = result.needs_count;
            if (draft === null) renderSource(result.periods);
            populateDestinations(result);
            const issues = {...result.validation_issues};
            const conflict = previousRoom && !field('room').value
                && result.conflicts?.find(item => item.key === previousRoom);
            if (conflict && !issues.room) issues.room = `${conflict.room} is unavailable.\n${conflict.periods.join('\n')}`;
            if (Object.keys(issues).length) reportFormWarning('', issues);
        } catch (error) {
            if (!controller.signal.aborted) {
                if (draft !== null) {
                    return availabilityError(error);
                } else reportFormWarning(availabilityError(error), error.validationIssues);
            }
        } finally {
            await minimumLoadingTime;
            if (scheduleRequest === controller) {
                scheduleRequest = undefined;
                setSubmissionLoading(false);
                roomFields.disabled = Boolean(editingPeriod) || !field('destination_campus').value;
                setLoading(false);
                if (preserveFilters && preview && field('room').value) await validateRoom();
            }
        }
    }

    async function proceed() {
        if (requestPending || !state.selected.length || (state.range && !state.range.ready)) return;
        requestPending = true;
        synchronize();
        form.reset();
        savedTimings = {};
        editingPeriod = undefined;
        sourcePage = 0;
        options(field('destination_campus'), 'Choose a campus', []);
        renderSource([]);
        try {
            await loadDestinations(true);
        } finally {
            requestPending = false;
            synchronize();
        }
    }

    for (const start of starts) {
        start.hidden = false;
        start.addEventListener('click', () => {
            for (const region of document.querySelectorAll('[data-cm-active]')) {
                region.querySelector('[data-cm-cancel]')?.click();
            }
            start.closest('details')?.removeAttribute('open');
            if (classroomPicker) pickerStarted = true;
            state.active = true;
            publish();
            if (start.dataset.runningTransfer && !timetable) navigatePicker(true);
            else if (timetable) search.focus();
            else document.querySelector('[data-timetable-room]:not([hidden])')?.focus();
        });
    }
    for (const bar of toolbars) bar.querySelector('[data-rt-proceed]').addEventListener('click', proceed);
    for (const button of document.querySelectorAll('[data-rt-cancel]')) button.addEventListener('click', cancel);
    for (const button of document.querySelectorAll('[data-cm-start]')) {
        button.addEventListener('click', () => {
            if (!state.active) return;
            pickerStarted = false;
            state = {active: false, selected: [], faculty: '', filter: false};
            publish();
        }, {capture: true});
    }
    dialog.querySelector('[data-rt-back]').addEventListener('click', () => { if (!saving) dialog.close(); });
    dialog.addEventListener('cancel', event => { if (saving || requestPending) event.preventDefault(); });
    for (const input of inputs) {
        input.addEventListener('change', () => toggleGroup([input], input.checked));
        cardOf(input).addEventListener('click', event => {
            if (!state.active) return;
            event.preventDefault();
            event.stopImmediatePropagation();
            if (!input.disabled && !input.closest('label').hidden) input.click();
        }, {capture: true});
    }
    for (const button of timetable?.querySelectorAll('.cu-slot-available') || []) {
        button.addEventListener('click', event => {
            if (!state.active) return;
            event.preventDefault();
            event.stopImmediatePropagation();
        }, {capture: true});
    }
    for (const control of dayControls) {
        control.addEventListener('change', () => toggleGroup(available(control.dataset.rtDay), control.checked));
    }
    all?.addEventListener('change', () => {
        if (state.range) changeRangeSelection(matchingRangeRows().map(period => period.key), all.checked);
        else toggleGroup(available(), all.checked);
    });
    rangeToggle?.addEventListener('click', () => {
        if (state.range) {
            rangeRequest?.abort();
            state.selected = state.range.prior;
            delete state.range;
            rangeRows = [];
            rangeReady = false;
            report('');
            publish();
        } else {
            const reference = state.selected.length === 1 ? state.selected[0] : null;
            state.range = {room: reference?.room || timetable.dataset.rtRoom,
                reference: reference?.key, from: '', to: '', excluded: [], prior: state.selected};
            loadRange();
            rangeFrom.focus();
        }
    });
    for (const input of [rangeFrom, rangeTo].filter(Boolean)) {
        input.addEventListener('change', () => {
            state.range.from = rangeFrom.value;
            state.range.to = rangeTo.value;
            loadRange({reset: true});
        });
    }
    search?.addEventListener('input', () => {
        state.faculty = search.value;
        if (!normalized(state.faculty)) state.filter = false;
        if (state.range && rangeReady) applyRangeSelection();
        else publish();
    });
    filter?.addEventListener('change', () => {
        state.filter = filter.checked;
        publish();
    });
    const destinationFilters = ['building', 'floor', 'room'];
    for (const name of [...destinationFilters.slice(0, -1), 'student_count']) {
        field(name).addEventListener('change', () => {
            if (name !== 'student_count') {
                for (const dependent of destinationFilters.slice(destinationFilters.indexOf(name) + 1)) {
                    field(dependent).value = '';
                }
            }
            filterDestinations();
            validateRoom();
        });
    }
    field('room').addEventListener('change', validateRoom);
    field('destination_campus').addEventListener('change', () => loadDestinations());
    field('student_count').addEventListener('input', () => {
        if (preview) invalidatePendingValidation();
    });
    dialog.addEventListener('close', () => scheduleRequest?.abort());

    const progressTitle = progress.querySelector('[data-rt-progress-title]');
    const progressTimeline = progress.querySelector('[data-rt-progress-timeline]');
    const progressMessage = progress.querySelector('[data-rt-progress-message]');
    const progressCheck = progress.querySelector('[data-rt-progress-check]');
    const progressClose = progress.querySelector('[data-rt-progress-close]');
    const progressMotion = progress.querySelector('animateMotion');
    const progressReceipt = progress.querySelector('[data-rt-progress-receipt]');
    let completedTimetable;

    function timetableDestination(room, campus, schedule) {
        const url = new URL(location.href);
        const slots = Object.values(schedule);
        const date = slots.map(period => period.date).sort()[0];
        for (const name of ['transfer', 'booking_id']) {
            url.searchParams.delete(name);
        }
        for (const [name, value] of Object.entries({room: room.key, campus, building: room.building, floor: room.floor, date})) {
            url.searchParams.set(name, value);
        }
        if ([0, 6].includes(new Date(date).getUTCDay())) url.searchParams.set('include_weekends', '1');
        if (slots.some(period => period.date === date && (period.start.slice(0, 5) < '08:00' || period.end.slice(0, 5) > '16:00'))) {
            url.searchParams.set('include_after_hours', '1');
        }
        return url;
    }

    function showProgressStage(stage) {
        [...progressTimeline.children].forEach((step, index) => {
            step.classList.toggle('rt-stage-done', index < stage);
            if (index === stage) step.setAttribute('aria-current', 'step');
            else step.removeAttribute('aria-current');
        });
    }

    function showProgress(status, title, message = '') {
        progress.dataset.status = status;
        progressTitle.textContent = title;
        progressMessage.textContent = message;
        progressTimeline.hidden = status !== 'pending';
        progressCheck.hidden = status !== 'success';
        progressClose.hidden = status === 'pending';
        progressReceipt.hidden = status !== 'success';
        if (!progress.open) progress.showModal();
        if (status === 'pending' && !window.matchMedia('(prefers-reduced-motion: reduce)').matches) progressMotion.beginElement();
        if (status !== 'pending') progressMotion.endElement();
        if (status !== 'pending') progressClose.focus();
    }

    progress.addEventListener('cancel', event => { if (saving) event.preventDefault(); });
    progressClose.addEventListener('click', () => progress.close());
    progress.addEventListener('close', () => {
        if (completedTimetable) location.replace(completedTimetable);
        else if (dialog.open) validateRoom();
    });

    form.addEventListener('submit', async event => {
        event.preventDefault();
        if (saving || editingPeriod || scheduleRequest || !validated || !validatedRoom || validatedSelection !== state.selected) return;
        const details = validated;
        const destination = validatedRoom;
        const back = dialog.querySelector('[data-rt-back]');
        const cancelButton = dialog.querySelector('[data-rt-cancel]');
        saving = submit.disabled = back.disabled = cancelButton.disabled = true;
        const sourceNumbers = [...new Set(sourcePeriods.map(period => period.code))].filter(Boolean);
        progress.querySelector('[data-rt-source-number]').textContent =
            `${sourceNumbers.length === 1 ? 'Room' : 'Rooms'} ${sourceNumbers.join(', ')}`;
        progress.querySelector('[data-rt-progress-source]').textContent =
            [...new Set(sourcePeriods.map(period => period.location.split(' · ').slice(0, -1).join(' · ')))].join(' / ');
        const destinationNumber = `Room ${destination.code}`;
        const destinationLocation = destination.label.split(' · ').slice(0, -1).join(' · ');
        progress.querySelector('[data-rt-destination-number]').textContent = destinationNumber;
        progress.querySelector('[data-rt-progress-destination]').textContent = destinationLocation;
        showProgressStage(0);
        showProgress('pending', 'Transferring Class...');
        try {
            const result = await request('save', state.selected, {
                ...details, reason: field('reason').value, remarks: field('remarks').value,
            });
            showProgressStage(1);
            completedTimetable = timetableDestination(destination, details.destination_campus, result.schedule);
            invalidate();
            state = {active: false, selected: [], faculty: '', filter: false};
            publish();
            dialog.close();
            if (hostingFrame) window.parent.dispatchEvent(new CustomEvent('room-transfer:saved', {detail: result}));
            progress.querySelector('[data-rt-success-room]').textContent = destinationNumber;
            progress.querySelector('[data-rt-success-location]').textContent = destinationLocation;
            progress.querySelector('[data-rt-success-schedule]').replaceChildren(...scheduleSummary(result.schedule).children);
            if (!window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
                await new Promise(resolve => window.setTimeout(resolve, 280));
                showProgressStage(2);
                await new Promise(resolve => window.setTimeout(resolve, 280));
            }
            showProgress('success', 'Class transferred successfully.');
        } catch (error) {
            invalidate();
            reportFormWarning(error.message, error.validationIssues);
            showProgress('error', 'Transfer could not be completed', formError.textContent);
        } finally {
            saving = back.disabled = cancelButton.disabled = false;
        }
    });

    window.addEventListener('room-transfer:selection', event => {
        if (!event.detail.active) pickerStarted = false;
        state = classroomPicker && !pickerStarted && !event.detail.selected.length
            ? {...event.detail, active: false}
            : event.detail;
        synchronize();
    });
    restore();
    if (classroomPicker && !state.selected.length) state.active = false;
    const url = new URL(location.href);
    if (url.searchParams.get('transfer') === 'running') {
        state.active = true;
        publish();
        if (!timetable && !url.searchParams.get('room')) {
            url.searchParams.delete('transfer');
            history.replaceState(history.state, '', url);
        }
    }
    synchronize();
    if (timetable && state.active && state.range) loadRange();
    window.addEventListener('pageshow', event => {
        preparing.hidden = true;
        if (!event.persisted) return;
        restore();
        if (classroomPicker && !state.selected.length) state.active = false;
        synchronize();
        if (timetable && state.active && state.range) loadRange();
    });
})();
