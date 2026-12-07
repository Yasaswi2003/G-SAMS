(() => {
    const dialog = document.getElementById('running-transfer');
    if (!dialog) return;
    const form = dialog.querySelector('form');
    const {employee_search: search, subject, reason, remarks, student_count: studentCount, csrfmiddlewaretoken} = form.elements;
    const employees = form.querySelector('[data-employee-results]');
    const employeeStatus = form.querySelector('[data-employee-status]');
    const facultyDetails = form.querySelector('[data-faculty-details]');
    const classList = form.querySelector('[data-running-classes]');
    const classStatus = form.querySelector('[data-class-status]');
    const details = form.querySelector('[data-transfer-source]');
    const countField = form.querySelector('[data-transfer-count]');
    const rooms = form.querySelector('[data-transfer-rooms]');
    const roomHint = form.querySelector('[data-transfer-room-hint]');
    const buildingFilter = form.elements.destination_building;
    const floorFilter = form.elements.destination_floor;
    const resetFilters = form.querySelector('[data-reset-room-filters]');
    const roomCount = form.querySelector('[data-room-count]');
    const roomFilterNotice = form.querySelector('[data-room-filter-notice]');
    const body = form.querySelector('.rt-body');
    const steps = form.querySelectorAll('[data-transfer-step]');
    const progress = form.querySelectorAll('.rt-progress li');
    const summary = form.querySelector('[data-transfer-summary]');
    const back = form.querySelector('[data-transfer-back]');
    const next = form.querySelector('[data-transfer-next]');
    const facultySearch = form.querySelector('[data-faculty-search]');
    const selectedFaculty = form.querySelector('[data-selected-faculty]');
    const roomChange = form.querySelector('[data-room-change]');
    const roomPair = form.querySelector('[data-room-pair]');
    const destinationDetails = form.querySelector('[data-destination-details]');
    const scheduleTitle = form.querySelector('[data-schedule-title]');
    const scheduleStatus = form.querySelector('[data-schedule-status]');
    const scheduleList = form.querySelector('[data-room-schedule]');
    const duration = form.querySelector('[data-transfer-duration]');
    const durationStatus = form.querySelector('[data-duration-status]');
    const durationPreview = form.querySelector('[data-duration-preview]');
    const durationFields = form.querySelector('[data-duration-fields]');
    const weekPresets = form.querySelector('[data-week-presets]');
    const sessionsReview = form.querySelector('[data-transfer-sessions]');
    const {scope, start_date: startDate, end_date: endDate, start_time: startTime, end_time: endTime} = form.elements;
    const optional = form.querySelector('[data-remarks-optional]');
    const capacity = form.querySelector('[data-transfer-capacity]');
    const status = form.querySelector('[data-transfer-status]');
    const submit = form.querySelector('[type="submit"]');
    const remarksError = document.getElementById('running-transfer-remarks-error');
    const endpoint = dialog.dataset.endpoint;
    const toastKey = 'class-utilization-transfer-toast';
    let chosen;
    let destination;
    let scheduleRequest;
    let buildings = [];
    let day;
    let plan;
    let durationTimer;
    let busy = false;
    let loading;
    let faculty;
    let current = 1;
    let searchTimer;
    let sourceKey = '';

    async function request(params, options) {
        const url = new URL(endpoint, location.href);
        url.search = new URLSearchParams(params);
        const response = await fetch(url, {cache: 'no-store', ...options});
        const data = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(data.error || 'Room Transfer could not load. Try again.');
        return data;
    }

    function node(tag, value, className) {
        const element = document.createElement(tag);
        if (value != null) element.textContent = value;
        if (className) element.className = className;
        return element;
    }

    function facts(values) {
        const list = node('dl');
        for (const [label, value] of Object.entries(values)) {
            const pair = node('div');
            pair.append(node('dt', label), node('dd', value === '' || value == null ? 'Not recorded' : value));
            list.append(pair);
        }
        return list;
    }

    function shortTime(value) {
        return value.replace(/(\d{2}:\d{2}):\d{2}/g, '$1');
    }

    function matchesRoomFilters(room) {
        return (!buildingFilter.value || room.building === buildingFilter.value) &&
            (!floorFilter.value || room.floor === floorFilter.value);
    }

    function floorLabel(floor) {
        return /^\d+$/.test(floor) ? 'Floor ' + floor : floor;
    }

    function updateFloors() {
        const selected = buildings.filter(building => !buildingFilter.value || building.key === buildingFilter.value);
        const floors = [...new Set(selected.flatMap(building => building.floors))]
            .sort((a, b) => a.localeCompare(b, undefined, {numeric: true}));
        floorFilter.replaceChildren(new Option('All Floors', ''), ...floors.map(floor => new Option(floorLabel(floor), floor)));
    }

    function setRoomFilters(options) {
        buildings = options;
        buildingFilter.replaceChildren(new Option('All Buildings', ''), ...buildings.map(building =>
            new Option(building.label, building.key)));
        updateFloors();
        roomFilterNotice.hidden = true;
    }

    function applyRoomFilters() {
        const hiddenSelection = destination && !matchesRoomFilters(destination);
        if (hiddenSelection) {
            destination = undefined;
            roomFilterNotice.textContent = 'The selected room is outside these filters. Select another room to continue.';
        }
        roomFilterNotice.hidden = !hiddenSelection;
        validate();
    }

    function validate() {
        const missingRemarks = reason.value === 'Other' && !remarks.value.trim();
        const counts = plan?.sessions.map(session => session.student_count) || [chosen?.student_count];
        const needsCount = counts.some(count => count == null);
        const entered = studentCount.validity.valid ? studentCount.valueAsNumber : NaN;
        const count = Math.max(...counts.filter(value => value != null), needsCount ? entered : 0);
        const knownCount = Number.isInteger(count) && count > 0;
        countField.hidden = !chosen || !needsCount;
        if (!knownCount || (destination && destination.capacity < count)) destination = undefined;
        const cards = rooms.querySelectorAll('[data-room-key]');
        let visibleCount = 0;
        for (const card of cards) {
            card.disabled = !knownCount || Number(card.dataset.seats) < count || !matchesRoomFilters(card.dataset);
            card.hidden = card.disabled;
            card.setAttribute('aria-pressed', String(card.dataset.roomKey === destination?.key));
            if (!card.disabled) visibleCount++;
        }
        const countLabel = visibleCount ? `Available Rooms (${visibleCount})` : 'No rooms are available for the full transfer period.';
        if (roomCount.textContent !== countLabel) roomCount.textContent = countLabel;
        roomHint.hidden = Boolean(visibleCount) || !(buildingFilter.value || floorFilter.value);
        roomHint.textContent = 'Try another building or floor.';
        resetFilters.disabled = !buildingFilter.value && !floorFilter.value;
        progress.forEach((step, index) => {
            step.classList.toggle('rt-completed', index + 1 < current);
            if (index + 1 === current) step.setAttribute('aria-current', 'step');
            else step.removeAttribute('aria-current');
        });
        for (const step of steps) {
            step.hidden = Number(step.dataset.transferStep) !== current;
        }
        facultySearch.hidden = Boolean(faculty);
        selectedFaculty.hidden = !faculty;
        back.hidden = current === 1;
        next.hidden = current === 4;
        next.disabled = busy || ![faculty, plan && knownCount, destination][current - 1];
        submit.hidden = current !== 4;
        roomChange.hidden = !destination;
        if (!destination) scheduleRequest?.abort();
        const originalRooms = plan ? [...new Set(plan.sessions.map(session => 'Room ' + session.code))].join(', ') : '';
        if (destination && current === 3) roomPair.replaceChildren(node('strong', 'From: ' + originalRooms),
            node('span', ' → '), node('strong', `To: Room ${destination.code}`));
        if (destination && current === 4) summary.replaceChildren(facts({
            Faculty: chosen.faculty, Subject: `${chosen.subject_code} – ${chosen.subject}`, Class: chosen.class_label,
            'Transfer scope': plan.label, 'Transfer dates': formattedDates(plan),
            'Affected sessions': plan.sessions.length, Students: count,
            'Room change': `${originalRooms} → Room ${destination.code}`,
            ...(reason.value ? {Reason: reason.value} : {}),
        }));
        const sourceWarning = details.querySelector('[data-source-warning]');
        if (sourceWarning) {
            const over = knownCount && chosen.capacity > 0 && count > chosen.capacity;
            sourceWarning.hidden = !over;
            sourceWarning.textContent = over ? `Over capacity – ${count} students in a ${chosen.capacity}-seat room.` : '';
        }
        remarks.required = current === 4 && reason.value === 'Other';
        optional.hidden = reason.value === 'Other';
        remarksError.hidden = !missingRemarks;
        remarks.setAttribute('aria-invalid', String(missingRemarks));
        submit.disabled = current !== 4 || busy || !chosen || !destination || !knownCount || !reason.value || missingRemarks;
        capacity.textContent = destination ? `Room ${destination.code} can accommodate all ${count} students.` : '';
    }

    function goTo(step) {
        current = step;
        status.textContent = '';
        validate();
        if (step === 4) sessionsReview.replaceChildren(sessionList(plan));
        body.scrollTop = 0;
        steps[step - 1].querySelector('h3').focus({preventScroll: true});
    }

    function showSource(source) {
        details.replaceChildren();
        details.hidden = !source;
        countField.hidden = !source || source.student_count != null;
        studentCount.value = '';
        duration.hidden = !source;
        if (!source) return;
        const summary = node('div', null, 'rt-source-head');
        summary.append(node('strong', `Room ${source.code}`), node('span', 'Occupied', 'rt-occupied'));
        if (source.capacity > 0) summary.append(node('span', `${source.capacity} seats`));
        details.append(node('p', 'From room', 'rt-source-label'), summary);
        const warning = node('p', null, 'rt-error');
        warning.dataset.sourceWarning = '';
        warning.hidden = true;
        details.append(warning);
    }

    function showRooms(available) {
        rooms.replaceChildren();
        for (const room of available) {
            const card = node('button', null, 'rt-destination');
            card.type = 'button';
            card.dataset.roomKey = room.key;
            card.dataset.seats = room.capacity;
            card.dataset.building = room.building;
            card.dataset.floor = room.floor;
            card.setAttribute('aria-pressed', 'false');
            card.append(node('strong', `Room ${room.code}`), node('span', 'Available', 'rt-free'),
                node('span', `${room.building_label} · ${floorLabel(room.floor)}`),
                node('span', `${room.type} · ${room.capacity} seats`));
            card.addEventListener('click', () => {
                destination = room;
                roomFilterNotice.hidden = true;
                validate();
                showDestinationSchedule(room);
                roomChange.querySelector('h4').focus();
            });
            rooms.append(card);
        }
    }

    async function showDestinationSchedule(room) {
        scheduleRequest?.abort();
        const controller = new AbortController();
        scheduleRequest = controller;
        destinationDetails.replaceChildren(node('strong', `Room ${room.code}`), facts({
            Building: room.building_label, Floor: floorLabel(room.floor), Category: room.type,
            Capacity: `${room.capacity} seats`,
        }));
        scheduleTitle.textContent = `Room ${room.code} – ${plan.start === plan.end ? 'Daily Schedule' : 'Schedule by Date'}`;
        scheduleList.replaceChildren();
        scheduleStatus.textContent = 'Loading daily schedule…';
        try {
            const data = await request({source: sourceKey, destination: room.key, ...scopeParams()},
                {signal: controller.signal});
            if (controller.signal.aborted) return;
            scheduleStatus.textContent = '';
            for (const daily of data.days || [data]) {
                const dailyList = node('ol', null, 'rt-room-schedule');
                for (const slot of daily.slots) {
                    const item = node('li');
                    item.append(node('strong', `${slot.start}–${slot.end}`, 'rt-schedule-time'));
                    const entries = node('div');
                    for (const entry of slot.entries) {
                        const event = node('div', null, 'rt-schedule-entry');
                        event.dataset.state = entry.status;
                        event.append(node('strong', entry.status));
                        if (entry.subject) event.append(node('span', entry.subject));
                        const description = [entry.faculty, entry.class_label,
                            entry.student_count == null ? '' : `${entry.student_count} students`].filter(Boolean).join(' · ');
                        if (description) event.append(node('small', description));
                        entries.append(event);
                    }
                    item.append(entries);
                    dailyList.append(item);
                }
                scheduleList.append(node('h5', daily.date), dailyList);
            }
        } catch (error) {
            if (!controller.signal.aborted) scheduleStatus.textContent = error.message;
        }
    }

    async function load(params, apply, message = status) {
        loading?.abort();
        const controller = new AbortController();
        loading = controller;
        message.textContent = 'Checking the timetable…';
        try {
            const data = await request(params, {signal: controller.signal});
            if (controller.signal.aborted) return;
            message.textContent = '';
            apply(data);
        } catch (error) {
            if (!controller.signal.aborted) message.textContent = error.message;
        }
    }

    function resetSource() {
        clearTimeout(durationTimer);
        sourceKey = '';
        chosen = destination = undefined;
        plan = undefined;
        durationStatus.textContent = '';
        durationPreview.replaceChildren();
        showSource();
        rooms.replaceChildren();
        setRoomFilters([]);
        validate();
    }

    function selectSource(key) {
        resetSource();
        sourceKey = key;
        load({source: key}, data => {
            chosen = data.sources.find(entry => entry.key === key);
            day = data.date;
            showSource(chosen);
            form.querySelector('input[name="scope"][value="class"]').checked = true;
            startDate.value = endDate.value = day;
            startTime.value = chosen.start.slice(0, 5);
            endTime.value = chosen.end.slice(0, 5);
            showScopeFields();
            showPlan(data);
            for (const item of classList.querySelectorAll('[data-activity]')) {
                item.setAttribute('aria-pressed', String(item.dataset.activity === sourceKey));
            }
            validate();
        }, classStatus);
    }

    function scopeParams() {
        return {scope: scope.value, start_date: startDate.value, end_date: endDate.value,
            start_time: startTime.value, end_time: endTime.value};
    }

    function formattedDates(data) {
        const display = value => new Intl.DateTimeFormat(undefined, {
            day: 'numeric', month: 'short', year: 'numeric', timeZone: 'UTC',
        }).format(new Date(value + 'T00:00:00Z'));
        return data.start === data.end ? display(data.start) : `${display(data.start)} – ${display(data.end)}`;
    }

    function sessionList(data) {
        const details = node('details');
        const count = data.sessions.length;
        details.append(node('summary', count + (count === 1 ? ' affected session' : ' affected sessions')));
        const list = node('ul');
        for (const session of data.sessions) {
            list.append(node('li', [shortTime(session.time), session.location,
                [session.subject_code, session.subject].join(' – '), session.class_label].filter(Boolean).join(' · ')));
        }
        details.append(list);
        return details;
    }

    function showPlan(data) {
        plan = data.plan;
        durationPreview.replaceChildren(sessionList(plan));
        if (plan.window.length) {
            const [start, end] = plan.window.map(value => {
                const [hours, minutes] = value.split(':').map(Number);
                return hours * 60 + minutes;
            });
            const minutes = end - start;
            const length = [Math.floor(minutes / 60) ? Math.floor(minutes / 60) + ' hr' : '',
                minutes % 60 ? minutes % 60 + ' min' : ''].filter(Boolean).join(' ');
            durationPreview.prepend(node('p', `${length} reserved. Scheduled class times stay the same.`));
        }
        showRooms(data.rooms);
        setRoomFilters(data.room_filters);
        validate();
    }

    function showScopeFields() {
        const mode = scope.value;
        durationFields.hidden = mode === 'class';
        weekPresets.hidden = mode !== 'range';
        form.querySelector('[data-duration-end]').hidden = mode !== 'range';
        for (const field of form.querySelectorAll('[data-duration-time]')) field.hidden = mode !== 'hours';
    }

    function reloadPlan() {
        if (!chosen) return;
        clearTimeout(durationTimer);
        loading?.abort();
        showScopeFields();
        plan = destination = undefined;
        rooms.replaceChildren();
        durationPreview.replaceChildren();
        durationStatus.textContent = 'Checking the transfer period…';
        validate();
        durationTimer = setTimeout(() => load({source: sourceKey, ...scopeParams()}, showPlan, durationStatus), 250);
    }

    for (const button of weekPresets.querySelectorAll('[data-week]')) {
        button.addEventListener('click', () => {
            if (button.dataset.week === 'custom') {
                startDate.focus();
                return;
            }
            const monday = new Date(day + 'T00:00:00Z');
            monday.setUTCDate(monday.getUTCDate() - (monday.getUTCDay() + 6) % 7 +
                (button.dataset.week === 'next' ? 7 : 0));
            const sunday = new Date(monday);
            sunday.setUTCDate(sunday.getUTCDate() + 6);
            startDate.value = monday.toISOString().slice(0, 10);
            endDate.value = sunday.toISOString().slice(0, 10);
            reloadPlan();
        });
    }

    function appendOption(list, lines, onClick, disabled = false) {
        const item = node('li');
        const button = node('button');
        button.type = 'button';
        button.disabled = disabled;
        button.append(...lines);
        button.addEventListener('click', onClick);
        item.append(button);
        list.append(item);
        return button;
    }

    function chooseSubject() {
        loading?.abort();
        classStatus.textContent = '';
        status.textContent = '';
        classList.replaceChildren();
        resetSource();
        if (!faculty || !subject.value) return;
        load({employee: faculty.id, subject: subject.value}, data => {
            for (const entry of data.classes) {
                const button = appendOption(classList, [
                    node('strong', shortTime(entry.time)), node('span', `${entry.subject_code} – ${entry.subject}`),
                    node('small', [entry.class_label, entry.location,
                        entry.student_count == null ? 'Student count unavailable' : `${entry.student_count} students`]
                        .filter(Boolean).join(' · ')),
                    node('span', entry.status, entry.running ? 'rt-free' : 'rt-not-running'),
                ], () => { if (sourceKey !== entry.key || !chosen) selectSource(entry.key); }, !entry.running);
                button.dataset.activity = entry.key;
                button.setAttribute('aria-pressed', 'false');
            }
            if (!data.classes.some(entry => entry.running)) {
                classStatus.textContent = 'No class was running at ' + data.checked_at + '. Only classes in progress can be transferred.';
            }
        }, classStatus);
    }

    function chooseFaculty(employee) {
        load({employee}, data => {
            faculty = data.faculty;
            facultyDetails.replaceChildren(node('strong', faculty.name || faculty.id), facts({
                'Employee ID': faculty.id, Department: faculty.department, Email: faculty.email, Phone: faculty.phone,
            }));
            subject.replaceChildren(new Option('Select a subject', ''), ...data.subjects.map(item =>
                new Option(`${item.code} – ${item.name}`, item.id)));
            validate();
            next.focus();
        }, employeeStatus);
    }

    function showEmployees(data) {
        if (!data.employees.length) employeeStatus.textContent = 'No matching faculty found.';
        for (const employee of data.employees) {
            appendOption(employees, [node('strong', employee.name || employee.id),
                node('small', [employee.id, employee.department || 'Department not recorded'].join(' · '))],
                () => chooseFaculty(employee.id));
        }
    }

    function open() {
        clearTimeout(searchTimer);
        loading?.abort();
        form.reset();
        current = 1;
        faculty = undefined;
        subject.replaceChildren();
        employees.replaceChildren();
        classList.replaceChildren();
        employeeStatus.textContent = classStatus.textContent = status.textContent = '';
        resetSource();
        if (!dialog.open) dialog.showModal();
        search.focus();
    }

    document.addEventListener('running-transfer:open', open);
    const entryUrl = new URL(location.href);
    if (entryUrl.searchParams.get('transfer') === 'running') {
        entryUrl.searchParams.delete('transfer');
        history.replaceState(history.state, '', entryUrl);
        open();
    }
    for (const trigger of document.querySelectorAll('[data-running-transfer]')) {
        const room = trigger.dataset.runningTransfer;
        if (room) request({room}).then(data => { trigger.hidden = !data.sources.length; }).catch(() => {});
        trigger.addEventListener('click', () => {
            trigger.closest('details')?.removeAttribute('open');
            const parent = window.frameElement?.closest('#cuTimetableModal')?.ownerDocument;
            if (parent?.getElementById(dialog.id)) {
                parent.dispatchEvent(new Event('running-transfer:open'));
            } else open();
        });
    }
    search.addEventListener('input', () => {
        clearTimeout(searchTimer);
        loading?.abort();
        employees.replaceChildren();
        employeeStatus.textContent = '';
        const term = search.value.trim();
        if (term.length >= 2) searchTimer = setTimeout(() => load({employee_search: term}, showEmployees, employeeStatus), 250);
    });
    search.addEventListener('keydown', event => {
        if (event.key === 'Enter') {
            event.preventDefault();
            employees.querySelector('button')?.focus();
        }
    });
    subject.addEventListener('change', chooseSubject);
    buildingFilter.addEventListener('change', () => {
        updateFloors();
        applyRoomFilters();
    });
    floorFilter.addEventListener('change', applyRoomFilters);
    resetFilters.addEventListener('click', () => {
        buildingFilter.value = '';
        updateFloors();
        applyRoomFilters();
        buildingFilter.focus();
    });
    form.querySelector('[data-change-employee]').addEventListener('click', open);
    back.addEventListener('click', () => goTo(current - 1));
    next.addEventListener('click', () => {
        if (!next.disabled) goTo(current + 1);
    });
    form.addEventListener('input', validate);
    duration.addEventListener('change', event => {
        if (event.target.name) reloadPlan();
    });
    dialog.addEventListener('close', () => {
        scheduleRequest?.abort();
        clearTimeout(searchTimer);
        clearTimeout(durationTimer);
        loading?.abort();
    });
    dialog.addEventListener('cancel', event => { if (busy) event.preventDefault(); });
    for (const button of dialog.querySelectorAll('[data-transfer-close]')) {
        button.addEventListener('click', () => { if (!busy) dialog.close(); });
    }
    form.addEventListener('submit', async event => {
        event.preventDefault();
        if (submit.disabled) return;
        busy = true;
        form.inert = true;
        validate();
        status.textContent = 'Transferring class…';
        try {
            const result = await request({}, {
                method: 'POST',
                headers: {'Content-Type': 'application/json', 'X-CSRFToken': csrfmiddlewaretoken.value},
                body: JSON.stringify({source: chosen.key, date: day, from_room: chosen.room,
                    room: destination.key, reason: reason.value, remarks: remarks.value,
                    student_count: studentCount.valueAsNumber, ...scopeParams(),
                    sessions: plan.sessions.map(session => `${session.date}:${session.key}`)}),
            });
            dialog.close();
            const target = window.frameElement?.closest('#cuTimetableModal') ? window.parent : window;
            try { target.sessionStorage.setItem(toastKey, result.message); } catch { /* Storage is optional. */ }
            target.location.reload();
        } catch (error) {
            status.textContent = error.message;
            busy = false;
            form.inert = false;
            validate();
            status.scrollIntoView({block: 'nearest'});
            submit.focus({preventScroll: true});
        }
    });
    try {
        const message = sessionStorage.getItem(toastKey);
        if (message && !window.frameElement) {
            sessionStorage.removeItem(toastKey);
            const toast = document.getElementById('running-transfer-toast');
            toast.hidden = false;
            toast.textContent = message;
            setTimeout(() => { toast.hidden = true; }, 6500);
        }
    } catch { /* Storage is optional. */ }
})();
