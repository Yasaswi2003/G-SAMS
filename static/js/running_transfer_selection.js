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
    let headcountValidationTimer;
    let requestPending = false;
    let saving = false;
    let rangeRows = [];
    let rangeReady = false;
    let rangeRequest;
    let rangeInputTimer;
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
    const cardOf = input => input.closest('.rt-pickable-slot')?.querySelector('.cu-slot-booked')
        || input.closest('label')?.nextElementSibling;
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

    function applyRangeSelection({replace = false} = {}) {
        const excluded = new Set(state.range.excluded);
        const selected = new Map(replace ? [] : state.selected.map(item => [item.key, item]));
        for (const period of matchingRangeRows()) {
            if (excluded.has(period.key)) selected.delete(period.key);
            else selected.set(period.key, {key: period.key, room: period.room, campus: state.range.campus});
        }
        state.selected = [...selected.values()];
        publish();
    }

    function changeRangeSelection(keys, checked) {
        const excluded = new Set(state.range.excluded);
        for (const key of keys) {
            const period = rangeRows.find(item => item.key === key);
            if (checked) {
                excluded.delete(key);
                if (period) state.selected = [...new Map([...state.selected,
                    {key: period.key, room: period.room, campus: state.range.campus}]
                .map(item => [item.key, item])).values()];
            } else {
                excluded.add(key);
                state.selected = state.selected.filter(item => item.key !== key);
            }
        }
        state.range.excluded = [...excluded];
        publish();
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
        const [year, month, day] = today.split('-').map(Number);
        const maxDate = new Date(Date.UTC(year, month - 1, day + 366)).toISOString().slice(0, 10);
        rangeFrom.min = today;
        rangeFrom.max = maxDate;
        rangeTo.min = range.from > today ? range.from : today;
        rangeTo.max = maxDate;
        const dateErrors = ['', ''];
        const dates = [range.from, range.to];
        if (dates.some(value => value && value < today)) {
            dates.forEach((value, index) => { if (value && value < today) dateErrors[index] = 'Past dates can\'t be accepted. Choose today or a future date.'; });
        } else if (dates.some(value => value && value > maxDate)) {
            dates.forEach((value, index) => { if (value && value > maxDate) dateErrors[index] = 'This date can\'t be accepted. Choose a date within the next year.'; });
        } else if (range.from && range.to && range.to < range.from) {
            dateErrors[1] = 'The end date can\'t be earlier than the start date.';
        } else if (range.from && range.to && (Date.parse(`${range.to}T00:00:00Z`) - Date.parse(`${range.from}T00:00:00Z`)) / 86400000 > 92) {
            dateErrors[1] = 'The date range can\'t exceed 93 days.';
        }
        [rangeFrom, rangeTo].forEach((input, index) => {
            input.setCustomValidity(dateErrors[index]);
            input.classList.toggle('rt-range-invalid', Boolean(dateErrors[index]));
            input.setAttribute('aria-invalid', String(Boolean(dateErrors[index])));
        });
        const dateError = dateErrors.find(Boolean);
        if (dateError) {
            rangeStatus.textContent = dateError;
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
            applyRangeSelection({replace: true});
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
        if (!normalized(state.faculty)) state.filter = false;
        filter.checked = state.filter;
        filter.disabled = !normalized(state.faculty);
        for (const bar of toolbars) {
            const filterLabel = bar.querySelector('[data-rt-filter-label]');
            if (filterLabel) filterLabel.hidden = !state.active || !normalized(state.faculty);
        }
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
            const input = card.closest('.rt-pickable-slot')?.querySelector('[data-rt-period]');
            const matchesFaculty = facultyMatches(card.dataset.teacher, card.dataset.teacherId);
            card.classList.toggle('rt-filtered', state.active && state.filter
                && (!matchesFaculty || (input && eligibleRangeKeys && !eligibleRangeKeys.has(input.dataset.rtPeriod))));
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
                : signal ? AbortSignal.any([signal, AbortSignal.timeout(action === 'maintenance_preview' ? 60000 : 30000)])
                    : AbortSignal.timeout(30000),
        });
        let data;
        try { data = await response.json(); }
        catch { throw new Error('The server did not return classroom availability. Refresh and try again.'); }
        if (!response.ok) {
            const error = new Error(data.error || 'Room Transfer could not be loaded.');
            error.validationIssues = data.validation_issues;
            error.maintenanceErrors = data.maintenance_errors;
            error.assignmentErrors = data.assignment_errors;
            throw error;
        }
        return data;
    }

    function options(select, placeholder, entries) {
        if (select.options.length === entries.length + 1
            && select.options[0].value === '' && select.options[0].text === placeholder
            && entries.every(([key, label, disabled = false], index) =>
                select.options[index + 1].value === key && select.options[index + 1].text === label
                && select.options[index + 1].disabled === disabled)) return;
        select.replaceChildren(new Option(placeholder, ''), ...entries.map(([key, label, disabled = false]) => {
            const option = new Option(label, key);
            option.disabled = disabled;
            return option;
        }));
    }

    let defaultRooms = [];
    const floorAvailability = new Map();
    let buildingAvailability;
    const availabilityLifetime = 15000;
    const selectedDefault = () => defaultRooms.find(room => room.key === field('room').value);
    const requiredDestinationFields = ['building', 'floor', 'room'];
    let showDestinationErrors = false;

    function updateDestinationErrors({shake = false} = {}) {
        const invalid = [];
        for (const name of requiredDestinationFields) {
            const select = field(name);
            const missing = !select.value || (name === 'room' && !selectedDefault());
            const showError = showDestinationErrors && missing;
            dialog.querySelector(`#rt-${name}-error`).hidden = !showError;
            if (showError) {
                select.setAttribute('aria-invalid', 'true');
                invalid.push(select);
            } else {
                select.removeAttribute('aria-invalid');
            }
            if (shake || !showError) select.classList.remove('rt-field-shake');
        }
        if (shake && invalid.length) {
            const first = invalid.find(select => !select.matches(':disabled'));
            if (first) first.focus();
            else invalid[0].scrollIntoView({block: 'nearest'});
            void invalid[0].offsetWidth;
            for (const select of invalid) select.classList.add('rt-field-shake');
        }
        return !invalid.length;
    }

    function roomOptionLabel(room, building, floor) {
        return [
            `Room ${room.code}${room.category ? ` (${room.category})` : ''}`,
            building ? '' : room.building_label,
            floor ? '' : `Floor ${room.floor}`,
            room.capacity === null ? 'Capacity not recorded' : `Capacity ${room.capacity}`,
        ].filter(Boolean).join(' · ');
    }

    function defaultCandidates() {
        const inheriting = sourcePeriods.filter(period => !overrides.has(period.key));
        const needed = Math.max(0, ...inheriting.map(period => headcount(period) || 0));
        if (!preview.period_rooms || !Object.keys(preview.period_rooms).length || !inheriting.length) {
            return {rooms: preview.rooms, needed};
        }
        const free = inheriting.map(period => new Map(
            (preview.period_rooms[period.key] || []).map(room => [room.key, room]),
        ));
        return {rooms: [...free[0].values()].filter(room => free.every(rooms => rooms.has(room.key))), needed};
    }

    function capacityOptions(rooms, needed, building, floor) {
        const group = room => room.capacity < needed ? 2 : room.capacity > needed + 10 ? 1 : 0;
        return rooms.filter(room => room.capacity >= Math.max(1, needed - 10))
            .sort((first, second) => group(first) - group(second) || first.capacity - second.capacity)
            .map(room => {
                const tooSmall = room.capacity < needed;
                const label = roomOptionLabel(room, building, floor);
                return [room.key, tooSmall ? `${label} · Too few seats` : label, tooSmall];
            });
    }

    function filterDestinations(recheckOverrides = false) {
        if (!preview) {
            updateDestinationErrors();
            return;
        }
        const requestedBuilding = field('building').value;
        const floor = field('floor').value;
        const room = field('room').value;
        const count = field('student_count').valueAsNumber || 0;
        const independent = !maintenanceMode();
        const available = preview.rooms.filter(item => item.capacity === null || item.capacity >= count);
        const availableBuildings = new Set(available.map(item => item.building));
        const buildings = independent ? preview.buildings : preview.buildings.filter(item => availableBuildings.has(item.key));
        options(field('building'), 'Choose a building', buildings.map(item => [item.key, item.label]));
        const building = buildings.some(item => item.key === requestedBuilding) ? requestedBuilding : '';
        field('building').value = building;
        const inBuilding = available.filter(item => !building || building === item.building);
        const floors = !building ? [] : independent ? availableFloors(preview)
            : [...new Set(inBuilding.map(item => item.floor))].sort();
        options(field('floor'), building && !floors.length ? 'No available floors' : 'Choose a floor',
            floors.map(value => [value, value]));
        const selectedFloor = floors.includes(floor) ? floor : '';
        field('floor').value = selectedFloor;
        field('floor').disabled = !floors.length;
        if (recheckOverrides && independent) {
            for (const period of sourcePeriods) {
                const override = overrides.get(period.key);
                if (override && (!fitsSelectedScope(override)
                    || !roomsForPeriod(preview, period).some(item => item.key === override.key))) {
                    overrides.delete(period.key);
                }
            }
        }
        const {rooms, needed} = independent ? defaultCandidates() : {rooms: inBuilding, needed: count};
        const onFloor = building && selectedFloor ? rooms
            .filter(item => item.building === building && item.floor === selectedFloor) : [];
        const matching = independent ? onFloor.filter(item => item.capacity >= needed) : onFloor;
        defaultRooms = matching;
        const placeholder = matching.length || !selectedFloor ? 'Choose a classroom' : 'No available classrooms';
        const entries = independent ? capacityOptions(onFloor, needed, building, selectedFloor)
            : matching.map(item => [item.key, roomOptionLabel(item, building, selectedFloor)]);
        options(field('room'), placeholder, entries);
        field('room').disabled = !matching.length;
        if (matching.some(item => item.key === room)) field('room').value = room;
        updateDestinationErrors();
        const status = dialog.querySelector('[data-rt-room-filter-status]');
        report(building && !floors.length ? 'No floors have a classroom available for the selected periods.'
            : !selectedFloor || matching.length ? '' : `No available classrooms on Floor ${selectedFloor} for the selected periods.`, status);
    }

    function availabilityError(error) {
        return error.name === 'TimeoutError' ? 'Availability checking timed out. Try again.' : error.message;
    }

    const formError = dialog.querySelector('[data-rt-error]');
    const conflictDetails = dialog.querySelector('[data-rt-conflict-details]');
    const conflictActions = dialog.querySelector('[data-rt-conflict-actions]');

    function offerSingleSource(result) {
        if (maintenanceMode() || result.overlapping_sources.length < 2) return;
        for (const key of result.overlapping_sources) {
            const room = result.periods.find(period => period.room === key);
            const keep = document.createElement('button');
            keep.type = 'button';
            keep.textContent = `Keep only Room ${room.code} periods`;
            keep.title = room.location;
            keep.addEventListener('click', async () => {
                state.selected = state.selected.filter(period => period.room === key);
                savedTimings = Object.fromEntries(state.selected.filter(period => savedTimings[period.key])
                    .map(period => [period.key, savedTimings[period.key]]));
                sourcePage = 0;
                publish();
                await loadDestinations(false, true);
                field('room').focus();
            });
            conflictActions.append(keep);
        }
        conflictActions.hidden = false;
    }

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
    const sourceRows = dialog.querySelector('[data-rt-source]');
    const overrides = new Map();
    const roomEditor = document.querySelector('[data-rt-room-override]');
    const overrideSelect = roomEditor.querySelector('[data-rt-override-room]');
    const overrideSave = roomEditor.querySelector('[data-rt-override-save]');
    const overrideStatus = roomEditor.querySelector('[data-rt-override-status]');
    let overrideRequest;
    let overridePeriod;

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
        sourceRows.replaceChildren();
        const periods = sourcePeriods.slice(offset, offset + sourcePageSize);
        for (const period of periods) {
            const row = sourceRows.insertRow();
            row.insertCell().textContent = scheduleDate.format(new Date(period.date));
            const roomCell = row.insertCell();
            const separator = period.location.lastIndexOf(' · ');
            const roomStart = separator < 0 ? 0 : separator + ' · '.length;
            roomCell.append(period.location.slice(0, roomStart));
            const roomNumber = document.createElement('span');
            roomNumber.className = 'rt-room-number';
            roomNumber.append(period.location.slice(roomStart));
            const editRoom = document.createElement('button');
            editRoom.type = 'button';
            editRoom.className = 'rt-inline-edit';
            editRoom.title = 'Change destination room';
            editRoom.setAttribute('aria-label', `Change destination room for ${period.subject || period.subject_code}, ${periodTime(period)}`);
            editRoom.dataset.rtRoomPeriod = period.key;
            editRoom.disabled = Boolean(editingPeriod);
            const pencil = document.createElement('i');
            pencil.className = 'bx bx-pencil';
            pencil.setAttribute('aria-hidden', 'true');
            editRoom.append(pencil);
            editRoom.addEventListener('click', () => openRoomOverride(period));
            roomNumber.append(editRoom);
            roomCell.append(roomNumber);
            const destination = overrides.get(period.key) || selectedDefault();
            if (destination && !maintenanceMode()) {
                const label = document.createElement('small');
                label.className = 'rt-row-destination';
                label.textContent = `Destination: Room ${destination.code}`;
                if (overrides.has(period.key) && preview && (
                    !fitsSelectedScope(destination) || !roomsForPeriod(preview, period).some(room => room.key === destination.key)
                )) {
                    label.textContent += ' (choose another room)';
                }
                roomCell.append(label);
            }
            for (const value of [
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
            const row = sourceRows.insertRow();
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
        if (editingPeriod || scheduleRequest) return;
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
                if (cell.isConnected) renderTimeCell(cell, period);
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
        [...sourceRows.querySelectorAll('[data-rt-inline-edit]')].find(button => button.dataset.rtInlineEdit === key)?.focus();
    }

    function invalidate() {
        const hadValidatedDestination = Boolean(validated);
        validated = undefined;
        validatedSelection = undefined;
        validatedRoom = undefined;
        submit.disabled = true;
        if (hadValidatedDestination) updateCapacityWarning();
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

    function populateDestinations(result, recheckOverrides = false) {
        preview = result;
        filterDestinations(recheckOverrides);
        reportFormWarning(result.schedule_warning || (maintenanceMode() && !result.rooms.length
            ? 'No classroom is available for all selected periods.' : ''));
    }

    const headcount = period => period.student_count ?? (field('student_count').valueAsNumber || null);
    const headcountGroup = dialog.querySelector('[data-rt-headcount-group]');
    const headcountLabel = headcountGroup.querySelector('[data-rt-headcount]');
    const capacityWarning = headcountGroup.querySelector('#rt-source-capacity-warning');
    const capacityEdit = headcountGroup.querySelector('[data-rt-capacity-edit]');
    capacityEdit.addEventListener('click', () => {
        if (saving || editingPeriod || roomFields.disabled) return;
        const room = field('room');
        const missing = ['building', 'floor'].map(field).find(select => !select.value && !select.disabled);
        if (missing) {
            missing.focus();
        } else if (room.disabled) {
            dialog.querySelector('[data-rt-room-filter-status]').scrollIntoView({block: 'nearest'});
        } else {
            room.focus();
            try { room.showPicker?.(); }
            catch { /* The focused picker can still be opened manually. */ }
        }
    });

    function availableFloors(result) {
        const count = result.needs_count ? field('student_count').valueAsNumber || 0 : 0;
        return Object.entries(result.floor_capacities || {})
            .filter(([, capacity]) => capacity === null || capacity >= count)
            .map(([floor]) => floor).sort((first, second) => first.localeCompare(second, undefined, {numeric: true}));
    }

    async function loadBuildingAvailability(selected, timeOptions, signal) {
        const scope = {destination_campus: field('destination_campus').value, destination_building: field('building').value};
        const key = JSON.stringify([scope, selected, timeOptions]);
        if (buildingAvailability?.key === key && Date.now() - buildingAvailability.loadedAt < availabilityLifetime) {
            return buildingAvailability.result;
        }
        const result = await request('preview', selected, {
            individual_rooms: true, scoped_availability: true, keep_schedule: true, ...scope, ...timeOptions,
        }, signal);
        if (!signal.aborted) buildingAvailability = {key, loadedAt: Date.now(), result};
        return result;
    }

    async function loadFloorAvailability(selected, timeOptions, signal) {
        const scope = {
            destination_campus: field('destination_campus').value,
            destination_building: field('building').value,
            destination_floor: field('floor').value,
        };
        const key = JSON.stringify([scope, selected, timeOptions]);
        const cached = floorAvailability.get(key);
        if (cached && Date.now() - cached.loadedAt < availabilityLifetime) return cached.result;
        const data = await request('preview', selected, {
            individual_rooms: true, scoped_availability: true, keep_schedule: true, ...scope, ...timeOptions,
        }, signal);
        const result = {
            rooms: data.room_keys.map(key => data.room_options[key]),
            period_rooms: Object.fromEntries(Object.entries(data.period_room_keys)
                .map(([period, keys]) => [period, keys.map(key => data.room_options[key])])),
            validation_issues: data.validation_issues,
            source_capacities: data.source_capacities,
        };
        if (!signal.aborted) {
            for (const [key, entry] of floorAvailability) {
                if (Date.now() - entry.loadedAt >= availabilityLifetime) floorAvailability.delete(key);
            }
            floorAvailability.set(key, {loadedAt: Date.now(), result});
        }
        return result;
    }

    function roomsForPeriod(result, period) {
        return (result.period_rooms?.[period.key] || [])
            .filter(room => {
                const count = headcount(period);
                return count === null || room.capacity === null || room.capacity >= count;
            });
    }

    function fitsSelectedScope(room) {
        return (!field('building').value || field('building').value === room.building)
            && (!field('floor').value || field('floor').value === room.floor);
    }

    function availableOverrideRooms(result, period) {
        const timing = savedTimings[period.key] || period;
        const occupied = new Set();
        for (const other of sourcePeriods) {
            if (other.key === period.key || other.date !== period.date) continue;
            const otherTiming = savedTimings[other.key] || other;
            if (durationInSeconds(timing.start, otherTiming.end) <= 0
                || durationInSeconds(otherTiming.start, timing.end) <= 0) continue;
            const assigned = overrides.get(other.key)?.key || field('room').value;
            if (assigned) occupied.add(assigned);
        }
        return (result.period_rooms?.[period.key] || [])
            .filter(room => fitsSelectedScope(room) && !occupied.has(room.key));
    }

    async function refreshRoomOverride(roomKey) {
        const controller = new AbortController();
        overrideRequest = controller;
        const selected = state.selected;
        const period = overridePeriod;
        overrideSelect.disabled = overrideSave.disabled = true;
        report('Checking classroom availability…', overrideStatus);
        try {
            const result = await loadFloorAvailability(selected, destinationTimeOptions(), controller.signal);
            if (controller.signal.aborted || !roomEditor.open || state.selected !== selected) return;
            const rooms = availableOverrideRooms(result, period);
            const defaultRoom = selectedDefault();
            const needed = headcount(period) || 0;
            const entries = capacityOptions(rooms.filter(room => room.key !== defaultRoom?.key), needed,
                field('building').value, field('floor').value);
            if (defaultRoom && rooms.some(room => room.key === defaultRoom.key && room.capacity >= needed)) {
                entries.unshift(['default', `Use default: Room ${defaultRoom.code}`]);
            } else if (!defaultRoom && overrides.has(period.key)) {
                entries.unshift(['default', 'Use the default classroom when selected']);
            }
            options(overrideSelect, entries.length ? 'Choose a classroom' : 'No available classrooms', entries);
            const stored = overrides.get(period.key)?.key;
            const requested = roomKey ?? (stored && stored !== defaultRoom?.key ? stored : defaultRoom ? 'default' : '');
            if (entries.some(([key, , disabled]) => key === requested && !disabled)) {
                overrideSelect.value = requested;
                report('', overrideStatus);
                if (roomKey !== undefined) {
                    if (requested === 'default') overrides.delete(period.key);
                    else overrides.set(period.key, rooms.find(room => room.key === requested));
                    preview = {...preview, ...result};
                    roomEditor.close();
                    validateRoom();
                    [...sourceRows.querySelectorAll('[data-rt-room-period]')]
                        .find(button => button.dataset.rtRoomPeriod === period.key)?.focus();
                    return;
                }
            } else {
                report(roomKey !== undefined || overrides.has(period.key)
                    ? 'That classroom is no longer available. Choose another classroom.'
                    : entries.length ? '' : 'No available classrooms for this schedule in the selected location.', overrideStatus);
            }
            overrideSelect.disabled = !entries.length;
        } catch (error) {
            if (!controller.signal.aborted) report(availabilityError(error), overrideStatus);
        } finally {
            if (overrideRequest === controller) {
                overrideRequest = undefined;
                overrideSave.disabled = overrideSelect.disabled || !overrideSelect.value;
            }
        }
    }

    function openRoomOverride(period) {
        if (saving || editingPeriod) return;
        showDestinationErrors = true;
        if (!updateDestinationErrors({shake: true}) || field('room').disabled || roomFields.disabled) return;
        if (maintenanceMode()) {
            field('room').focus();
            return;
        }
        overridePeriod = period;
        roomEditor.querySelector('[data-rt-override-period]').textContent =
            `${period.subject || period.subject_code} · ${periodTime({...period, ...savedTimings[period.key]})}`;
        options(overrideSelect, 'Checking availability…', []);
        roomEditor.showModal();
        refreshRoomOverride();
    }

    overrideSelect.addEventListener('change', () => { overrideSave.disabled = !overrideSelect.value; });
    roomEditor.querySelector('[data-rt-override-cancel]').addEventListener('click', () => roomEditor.close());
    roomEditor.addEventListener('close', () => overrideRequest?.abort());
    overrideSave.addEventListener('click', () => {
        if (!overrideRequest && overrideSelect.value) refreshRoomOverride(overrideSelect.value);
    });

    function updateCapacityWarning(periods = maintenanceReview?.periods ?? sourcePeriods) {
        const insufficient = new Set();
        for (const period of periods) {
            const count = headcount(period);
            if (Number.isInteger(period.capacity) && period.capacity > 0 && count > period.capacity) {
                insufficient.add(`${period.location} has ${period.capacity} recorded seats for ${count} students.`);
            }
        }
        const sufficient = periods.length > 0 && periods.every(period => {
            const room = (!maintenanceMode() && overrides.get(period.key)) || selectedDefault();
            const count = headcount(period);
            return count > 0 && Number.isInteger(room?.capacity) && room.capacity >= count;
        });
        report(insufficient.size && !sufficient ? `Original room capacity warning. ${[...insufficient].join(' ')}` : '',
            capacityWarning);
        capacityEdit.hidden = !insufficient.size || sufficient;
        if (!capacityEdit.hidden) {
            const needed = Math.max(...periods.map(period => headcount(period) || 0));
            capacityEdit.querySelector('span').textContent = `Choose a room with at least ${needed} seats`;
        }
        headcountGroup.hidden = headcountLabel.hidden && capacityWarning.hidden;
    }

    function refreshSourceCapacities(capacities) {
        if (capacities) {
            for (const period of sourcePeriods) {
                if (Object.hasOwn(capacities, period.room)) period.capacity = capacities[period.room];
            }
        }
        updateCapacityWarning();
    }

    const affectedSection = dialog.querySelector('[data-rt-affected]');
    let maintenanceReview, maintenanceRequest, maintenanceDraft;

    const maintenanceMode = () => Boolean(maintenanceDraft) && field('reason').value === 'Room maintenance';

    function maintenanceValues() {
        const {start_date, start_time, end_date, end_time, description, schedule} = maintenanceDraft;
        return {start_date, start_time, end_date, end_time, description, handoff: schedule};
    }

    function updateMaintenanceSubmit() {
        submit.disabled = !maintenanceReview || Boolean(maintenanceRequest) || Boolean(saving)
            || Boolean(Object.keys(maintenanceReview.validation_issues).length)
            || !field('room').value;
    }

    async function reviewMaintenance() {
        maintenanceRequest?.abort();
        maintenanceRequest = undefined;
        maintenanceReview = undefined;
        affectedSection.hidden = true;
        invalidatePendingValidation();
        if (!maintenanceMode()) return;
        preview = undefined;
        field('room').disabled = true;
        const maintenance = maintenanceValues();
        const controller = new AbortController();
        maintenanceRequest = controller;
        reportFormWarning();
        setSubmissionLoading(true);
        try {
            const result = await request('maintenance_preview', state.selected, {
                reason: field('reason').value, maintenance, from_room: maintenanceDraft?.room ?? state.range?.room,
                destination_campus: field('destination_campus').value, single_destination: true, ...destinationTimeOptions(),
            }, controller.signal);
            if (controller.signal.aborted || !dialog.open) return;
            maintenanceReview = result;
            headcountLabel.hidden = !result.needs_count;
            field('student_count').required = result.needs_count;
            updateCapacityWarning();
            populateDestinations(result);
            affectedSection.textContent = `${result.periods.length} periods to transfer. Use Available Classroom above to choose their destination.`;
            affectedSection.hidden = false;
            if (Object.keys(result.validation_issues).length) reportFormWarning('', result.validation_issues);
        } catch (error) {
            if (!controller.signal.aborted) {
                reportFormWarning(Object.values(error.maintenanceErrors || {}).join(' ') || availabilityError(error), error.validationIssues);
            }
        } finally {
            if (maintenanceRequest === controller) {
                maintenanceRequest = undefined;
                setSubmissionLoading(false);
                updateMaintenanceSubmit();
            }
        }
    }

    function updateMaintenanceReason() {
        if (maintenanceMode()) {
            field('room').required = true;
            conflictActions.hidden = true;
            reviewMaintenance();
        } else {
            const leavingMaintenance = maintenanceDraft && (maintenanceRequest || maintenanceReview || !preview);
            maintenanceRequest?.abort();
            maintenanceRequest = maintenanceReview = undefined;
            affectedSection.hidden = true;
            if (dialog.open && leavingMaintenance) loadDestinations(false, true);
        }
    }

    field('reason').addEventListener('change', updateMaintenanceReason);
    async function validateRoom() {
        clearTimeout(headcountValidationTimer);
        headcountValidationTimer = undefined;
        if (maintenanceMode()) {
            updateMaintenanceSubmit();
            return;
        }
        if (editingPeriod) return;
        const room = field('room').value;
        invalidatePendingValidation();
        updateCapacityWarning();
        renderSourcePage(sourcePage);
        const effective = Object.fromEntries(sourcePeriods.map(period => [
            period.key, overrides.get(period.key)?.key || room,
        ]));
        const complete = Object.values(effective).every(Boolean) && sourcePeriods.length > 0;
        if (!room && preview?.rooms.length) reportFormWarning('', preview.validation_issues);
        if (!complete || !selectedDefault() || !preview) return;
        const timeOptions = destinationTimeOptions();
        const controller = new AbortController();
        scheduleRequest = controller;
        setSubmissionLoading(true);
        const details = {
            room, student_count: field('student_count').valueAsNumber,
            destination_campus: field('destination_campus').value, keep_schedule: true, individual_rooms: true, ...timeOptions,
        };
        if (overrides.size) {
            Object.assign(details, {
                destinations: effective,
                destination_building: field('building').value, destination_floor: field('floor').value,
            });
        }
        reportFormWarning();
        try {
            const selection = state.selected;
            const result = await request(overrides.size ? 'validate_bulk' : 'validate_destination', selection, details, controller.signal);
            if (controller.signal.aborted || selection !== state.selected) return;
            validated = details;
            validatedSelection = selection;
            validatedRoom = overrides.get(sourcePeriods[0].key) || selectedDefault();
            refreshSourceCapacities(result.source_capacities);
            submit.disabled = false;
        } catch (error) {
            if (!controller.signal.aborted) {
                floorAvailability.clear();
                reportFormWarning(assignmentWarning(error), error.validationIssues);
            }
        } finally {
            if (scheduleRequest === controller) {
                scheduleRequest = undefined;
                setSubmissionLoading(false);
            }
        }
    }

    function assignmentWarning(error) {
        if (!error.assignmentErrors) return availabilityError(error);
        return sourcePeriods.filter(period => error.assignmentErrors[period.key])
            .map(period => `${period.subject || period.subject_code}: ${error.assignmentErrors[period.key]}`).join('\n');
    }

    async function loadDestinations(initial = false, preserveFilters = false, draft = null, recheckOverrides = false) {
        const previousRoom = preserveFilters ? field('room').value : '';
        const previousPreview = preview;
        if (!preserveFilters) {
            options(field('building'), 'Choose a building', []);
            options(field('floor'), 'Choose a floor', []);
            field('floor').disabled = true;
            options(field('room'), 'Choose a classroom', []);
            defaultRooms = [];
            updateDestinationErrors();
        }
        const timeOptions = destinationTimeOptions(draft ?? savedTimings);
        invalidatePendingValidation();
        if (draft === null && !recheckOverrides) preview = undefined;
        field('room').disabled = true;
        report('', dialog.querySelector('[data-rt-room-filter-status]'));
        reportFormWarning();
        conflictActions.hidden = true;
        conflictActions.replaceChildren();
        if (initial) {
            setLoading(true);
        } else {
            setSubmissionLoading(true);
        }
        if (!preserveFilters) {
            roomFields.disabled = true;
        }
        if (initial) dialog.showModal();
        const controller = new AbortController();
        scheduleRequest = controller;
        const selected = state.selected;
        try {
            const scoped = !maintenanceMode() && preserveFilters && previousPreview && field('building').value;
            let result;
            if (scoped) {
                const buildingResult = await loadBuildingAvailability(selected, timeOptions, controller.signal);
                result = {...previousPreview, ...buildingResult, rooms: [], period_rooms: {}};
                if (controller.signal.aborted) return;
                const floor = field('floor').value;
                if (floor && availableFloors(result).includes(floor)) {
                    Object.assign(result, await loadFloorAvailability(selected, timeOptions, controller.signal));
                    if (!result.rooms.length && !overrides.size) {
                        result.floor_capacities = {...result.floor_capacities};
                        delete result.floor_capacities[floor];
                        buildingAvailability = undefined;
                    }
                }
            } else {
                result = await request('preview', selected, {
                    individual_rooms: !maintenanceMode(), scoped_availability: !maintenanceMode() && draft === null,
                    keep_schedule: true,
                    destination_campus: initial ? '' : field('destination_campus').value, ...timeOptions,
                }, controller.signal);
            }
            if (controller.signal.aborted || selected !== state.selected || !dialog.open) return;
            if (draft !== null) {
                savedTimings = draft;
                editingPeriod = undefined;
            }
            options(field('destination_campus'), 'Choose a campus', result.campuses.map(campus => [campus, campus]));
            field('destination_campus').value = result.campus;
            headcountLabel.hidden = !result.needs_count;
            field('student_count').required = result.needs_count;
            if (!scoped && draft === null) renderSource(result.periods);
            if (scoped) refreshSourceCapacities(result.source_capacities);
            else updateCapacityWarning(result.periods);
            const previousOverrides = overrides.size;
            populateDestinations(result, recheckOverrides);
            if (scoped && (previousOverrides !== overrides.size || previousRoom !== field('room').value)) {
                renderSourcePage(sourcePage);
            }
            const issues = {...result.validation_issues};
            const conflict = previousRoom && !field('room').value
                && result.conflicts?.find(item => item.key === previousRoom);
            if (conflict && !issues.room) issues.room = `${conflict.room} is unavailable.\n${conflict.periods.join('\n')}`;
            if (Object.keys(issues).length) reportFormWarning('', issues);
            offerSingleSource(result);
        } catch (error) {
            if (!controller.signal.aborted) {
                if (draft !== null) {
                    return availabilityError(error);
                } else reportFormWarning(availabilityError(error), error.validationIssues);
            }
        } finally {
            if (scheduleRequest === controller) {
                scheduleRequest = undefined;
                setSubmissionLoading(false);
                roomFields.disabled = Boolean(editingPeriod) || !field('destination_campus').value;
                setLoading(false);
                if (maintenanceMode() && !editingPeriod) {
                    await reviewMaintenance();
                } else if (preview && (field('room').value || overrides.size)) await validateRoom();
            }
        }
    }

    async function proceed() {
        if (requestPending || !state.selected.length || (state.range && !state.range.ready)) return;
        requestPending = true;
        synchronize();
        form.reset();
        floorAvailability.clear();
        buildingAvailability = undefined;
        overrides.clear();
        defaultRooms = [];
        showDestinationErrors = false;
        updateDestinationErrors();
        maintenanceDraft = maintenanceReview = undefined;
        updateMaintenanceReason();
        savedTimings = {};
        editingPeriod = undefined;
        sourcePage = 0;
        options(field('destination_campus'), 'Choose a campus', []);
        renderSource([]);
        updateCapacityWarning([]);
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
        const updateRange = () => {
            state.range.from = rangeFrom.value;
            state.range.to = rangeTo.value;
            clearTimeout(rangeInputTimer);
            rangeInputTimer = setTimeout(() => loadRange({reset: true}), 120);
        };
        input.addEventListener('input', updateRange);
        input.addEventListener('change', updateRange);
    }
    search?.addEventListener('input', () => {
        state.faculty = search.value;
        // Apply filtering only after the user opts in for the current query.
        state.filter = false;
        publish();
    });
    filter?.addEventListener('change', () => {
        state.filter = filter.checked;
        publish();
    });
    for (const name of ['building', 'floor']) {
        field(name).addEventListener('change', () => {
            if (name === 'building' && !maintenanceMode() && field('building').value) {
                field('floor').disabled = true;
                loadDestinations(false, true, null, true);
                return;
            }
            filterDestinations(true);
            if (maintenanceMode()) {
                updateMaintenanceSubmit();
            } else if (field('building').value && field('floor').value) {
                renderSourcePage(sourcePage);
                loadDestinations(false, true, null, true);
            } else {
                validateRoom();
            }
        });
    }
    field('room').addEventListener('change', () => {
        updateDestinationErrors();
        validateRoom();
    });
    field('destination_campus').addEventListener('change', () => {
        overrides.clear();
        if (maintenanceMode()) reviewMaintenance();
        else loadDestinations();
    });
    field('student_count').addEventListener('input', () => {
        updateCapacityWarning();
        if (maintenanceMode()) {
            filterDestinations();
            updateMaintenanceSubmit();
        } else if (preview && !(scheduleRequest && field('room').disabled)) {
            invalidatePendingValidation();
            clearTimeout(headcountValidationTimer);
            headcountValidationTimer = setTimeout(recheckHeadcount, 250);
        }
    });
    field('student_count').addEventListener('change', () => {
        if (headcountValidationTimer !== undefined) recheckHeadcount();
    });
    function recheckHeadcount() {
        clearTimeout(headcountValidationTimer);
        headcountValidationTimer = undefined;
        if (!dialog.open || editingPeriod || saving || (scheduleRequest && field('room').disabled)) return;
        filterDestinations();
        validateRoom();
    }
    dialog.addEventListener('close', () => {
        clearTimeout(headcountValidationTimer);
        headcountValidationTimer = undefined;
        scheduleRequest?.abort();
        maintenanceRequest?.abort();
    });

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

    function startTransferProgress(periods, destination, destinationCount = 1, title = 'Transferring Class...') {
        const sourceNumbers = [...new Set(periods.map(period => period.code).filter(Boolean))];
        const locations = [...new Set(periods.map(period => period.location.split(' · ').slice(0, -1).join(' · ')))];
        const destinationNumber = destinationCount > 1 ? `${destinationCount} classrooms` : `Room ${destination.code}`;
        const destinationLocation = destinationCount > 1 ? '' : destination.label.split(' · ').slice(0, -1).join(' · ');
        progress.querySelector('[data-rt-source-number]').textContent =
            `${sourceNumbers.length === 1 ? 'Room' : 'Rooms'} ${sourceNumbers.join(', ')}`;
        progress.querySelector('[data-rt-progress-source]').textContent = locations.join(' / ');
        progress.querySelector('[data-rt-destination-number]').textContent = destinationNumber;
        progress.querySelector('[data-rt-progress-destination]').textContent = destinationLocation;
        showProgressStage(0);
        showProgress('pending', title);
        return {destinationNumber, destinationLocation};
    }

    async function finishTransferProgress(title, message, {receipt = true} = {}) {
        if (!window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
            await new Promise(resolve => window.setTimeout(resolve, 280));
            showProgressStage(2);
            await new Promise(resolve => window.setTimeout(resolve, 280));
        }
        showProgress('success', title, message);
        progressReceipt.hidden = !receipt;
    }

    progress.addEventListener('cancel', event => { if (saving) event.preventDefault(); });
    progressClose.addEventListener('click', () => progress.close());
    progress.addEventListener('close', () => {
        if (completedTimetable) location.replace(completedTimetable);
        else if (dialog.open) validateRoom();
    });

    async function saveMaintenanceTransfer() {
        if (!maintenanceReview || submit.disabled || !form.reportValidity()) return;
        const destination = selectedDefault();
        if (!destination) return;
        const maintenance = maintenanceValues();
        saving = submit.disabled = true;
        startTransferProgress(maintenanceReview.periods, destination, 1, 'Transferring classes and scheduling maintenance…');
        try {
            const result = await request('save', state.selected, {
                reason: field('reason').value, remarks: field('remarks').value, maintenance,
                room: field('room').value, reviewed_periods: maintenanceReview.periods.map(period => period.key),
                from_room: maintenanceDraft?.room ?? state.range?.room,
                destination_campus: field('destination_campus').value,
                student_count: field('student_count').valueAsNumber, ...destinationTimeOptions(),
            });
            showProgressStage(1);
            const historyUrl = new URL(dialog.dataset.historyUrl, location.origin);
            historyUrl.searchParams.set('open', `transfer-group-${result.transfer_id}`);
            completedTimetable = historyUrl;
            state = {active: false, selected: [], faculty: '', filter: false};
            publish();
            dialog.close();
            await finishTransferProgress('Classes transferred and maintenance scheduled', result.message, {receipt: false});
        } catch (error) {
            if (error.maintenanceErrors) {
                progress.close();
                reportFormWarning(Object.values(error.maintenanceErrors).join(' '));
            } else {
                reportFormWarning(error.message, error.validationIssues);
                showProgress('error', 'Transfer and maintenance could not be completed', error.message);
            }
        } finally {
            saving = false;
            updateMaintenanceSubmit();
        }
    }

    form.addEventListener('submit', async event => {
        event.preventDefault();
        if (maintenanceMode()) {
            if (!saving && !editingPeriod && !maintenanceRequest) await saveMaintenanceTransfer();
            return;
        }
        if (saving || editingPeriod || scheduleRequest || !validated || !validatedRoom || validatedSelection !== state.selected) return;
        const details = validated;
        const destination = validatedRoom;
        const destinationCount = details.destinations ? new Set(Object.values(details.destinations)).size : 1;
        const back = dialog.querySelector('[data-rt-back]');
        const cancelButton = dialog.querySelector('[data-rt-cancel]');
        saving = submit.disabled = back.disabled = cancelButton.disabled = true;
        const {destinationNumber, destinationLocation} = startTransferProgress(sourcePeriods, destination, destinationCount);
        try {
            const result = await request('save', state.selected, {
                ...details, reason: field('reason').value, remarks: field('remarks').value,
            });
            showProgressStage(1);
            if (destinationCount > 1) {
                completedTimetable = new URL(dialog.dataset.historyUrl, location.origin);
                completedTimetable.searchParams.set('open', `transfer-group-${result.transfer_id}`);
            } else {
                completedTimetable = timetableDestination(destination, details.destination_campus, result.schedule);
            }
            invalidate();
            state = {active: false, selected: [], faculty: '', filter: false};
            publish();
            dialog.close();
            if (hostingFrame) window.parent.dispatchEvent(new CustomEvent('room-transfer:saved', {detail: result}));
            progress.querySelector('[data-rt-success-room]').textContent = destinationNumber;
            progress.querySelector('[data-rt-success-location]').textContent = destinationLocation;
            progress.querySelector('[data-rt-success-schedule]').replaceChildren(...scheduleSummary(result.schedule).children);
            await finishTransferProgress('Class transferred successfully.');
        } catch (error) {
            invalidate();
            floorAvailability.clear();
            reportFormWarning(assignmentWarning(error), error.validationIssues);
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
    if (timetable && new URLSearchParams(location.search).has('maintenance_transfer')) {
        let draft;
        try {
            draft = JSON.parse(sessionStorage.getItem('gsams-maintenance-transfer'));
            sessionStorage.removeItem('gsams-maintenance-transfer');
        } catch {}
        if (draft?.room === timetable.dataset.rtRoom) {
            state = {active: false, selected: [], faculty: '', filter: false};
            maintenanceDraft = draft;
            options(field('destination_campus'), 'Choose a campus', [[draft.campus, draft.campus]]);
            field('destination_campus').value = draft.campus;
            field('reason').value = 'Room maintenance';
            dialog.showModal();
            updateMaintenanceReason();
        }
    }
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
