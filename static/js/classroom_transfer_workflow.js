(() => {
    const app = document.getElementById('ct-workflow');
    const get = name => document.getElementById('rt-' + name);
    const form = get('form');
    const fields = form.elements;
    const status = get('status');
    const tabs = Array.from(app.querySelectorAll('[role="tab"]'));
    const selected = new Map();
    let recordId = null;
    let editing = false;
    let faculty;
    let week;
    let value = '';
    let rooms = [];
    const initialRoomCount = 10;
    let showAllRooms = false;
    let room;
    let preferredRoom = '';
    let busy = false;
    let reviewed;
    let roomsReady = false;
    let roomTimer;
    let roomVersion = 0;
    let searchTimer;
    let searchVersion = 0;
    const sourceFields = ['campus', 'building', 'floor', 'room'];

    async function api(path, query, payload) {
        const url = new URL(path, location.href);
        Object.entries(query || {}).forEach(([key, val]) => { if (val) url.searchParams.set(key, val); });
        const options = payload ? {method: 'POST', headers: {
            'Content-Type': 'application/json', 'X-CSRFToken': fields.csrfmiddlewaretoken.value,
        }, body: JSON.stringify(payload)} : {headers: {Accept: 'application/json'}};
        const response = await fetch(url, options);
        const data = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(data.error || 'The request failed. Reload and try again.');
        return data;
    }

    function options(select, placeholder, list, current = '') {
        select.replaceChildren(new Option(placeholder, ''),
            ...list.map(item => new Option(item.label, item.value)));
        select.value = current;
    }

    function facts(list, data) {
        list.replaceChildren();
        for (const [label, val] of Object.entries(data)) {
            const term = document.createElement('dt');
            const definition = document.createElement('dd');
            term.textContent = label;
            definition.textContent = val || 'Not recorded';
            list.append(term, definition);
        }
        list.hidden = false;
    }

    function tokenData(token) {
        const value = token.split(':')[0].replace(/-/g, '+').replace(/_/g, '/');
        return JSON.parse(atob(value));
    }

    function draft(action) {
        const data = {
            action, id: recordId, empid: faculty?.id || get('employee').value.trim(), subject: value,
            week: week?.week || '', room: preferredRoom, slots: Array.from(selected.values(), slot => slot.transfer_token),
        };
        for (const key of ['type', 'effective', 'end', 'reason', 'other', 'remarks', 'seats']) data[key] = fields[key].value;
        if (data.type !== 'temporary') data.end = '';
        if (data.reason !== 'Other') data.other = '';
        data.available_only = Boolean(room?.can_transfer_available);
        if (editing) data.modification_reason = fields.modification_reason.value.trim();
        return data;
    }

    function refreshControls() {
        const hasReason = fields.reason.value && (fields.reason.value !== 'Other' || fields.other.value.trim());
        get('continue').disabled = busy || !roomsReady || !room || !hasReason ||
            (editing && !fields.modification_reason.value.trim());
        get('continue').textContent = reviewed ? 'Confirm Transfer' : 'Review Transfer';
        get('save').disabled = busy;
        get('save').hidden = editing;
        get('cancel').disabled = busy;
    }

    async function run(message, work) {
        if (busy) return;
        busy = true;
        const focused = document.activeElement;
        get('inputs').inert = true;
        status.textContent = message;
        form.setAttribute('aria-busy', 'true');
        refreshControls();
        try {
            await work();
            if (status.textContent === message) status.textContent = '';
        } catch (error) {
            status.textContent = error.message;
        } finally {
            busy = false;
            get('inputs').inert = false;
            form.setAttribute('aria-busy', 'false');
            refreshControls();
            if (document.activeElement === document.body) focused?.focus();
        }
    }

    function invalidateReview() {
        reviewed = undefined;
        get('review').hidden = true;
    }

    function clearSelection() {
        selected.clear();
        room = undefined;
        preferredRoom = '';
        invalidateReview();
        renderSelection();
        updateRooms();
    }

    async function lookup(id) {
        const data = await api(app.dataset.timetable, {empid: id, edit: editing ? recordId : ''});
        faculty = data.faculty;
        week = data;
        get('employee').value = faculty.id;
        get('match-wrap').hidden = true;
        facts(get('faculty'), {
            'Employee ID': faculty.id, 'Faculty name': faculty.name, 'Official email': faculty.email,
            'Phone': faculty.phone, 'Department': faculty.department, 'Designation': faculty.designation,
            'Campus': faculty.campus, 'Employee status': faculty.status,
        });
        if (!data.subjects.length) status.textContent = 'This faculty member has no subjects this week. Browse weeks to locate another term.';
        renderSubjects();
        get('subject-section').hidden = false;
        get('timetable-section').hidden = false;
        get('grid').textContent = 'Choose a subject to see its timetable.';
        get('source-filters').hidden = true;
        get('select-all').hidden = true;
    }

    function search() {
        clearTimeout(searchTimer);
        searchVersion++;
        run('Looking up faculty…', async () => {
            const term = get('employee').value.trim();
            if (!term) throw new Error('Enter an employee ID or faculty name.');
            const matches = (await api(app.dataset.faculty, {q: term})).results;
            const exact = matches.find(item => item.id.toUpperCase() === term.toUpperCase());
            if (exact || matches.length === 1) await lookup((exact || matches[0]).id);
            else if (matches.length) {
                options(get('matches'), 'Select a faculty member', matches.map(item => ({
                    value: item.id, label: [item.name, item.id].filter(Boolean).join(' | '),
                })));
                get('match-wrap').hidden = false;
            } else await lookup(term);
        });
    }

    function suggest(term) {
        const version = ++searchVersion;
        searchTimer = setTimeout(async () => {
            try {
                const matches = (await api(app.dataset.faculty, {q: term})).results;
                if (version !== searchVersion || busy) return;
                const exact = matches.find(item => item.id.toUpperCase() === term.toUpperCase());
                const name = matches.length === 1 && matches[0].name.toUpperCase() === term.toUpperCase()
                    ? matches[0] : null;
                if (exact || name) {
                    run('Loading faculty…', () => lookup((exact || name).id));
                } else if (matches.length) {
                    options(get('matches'), 'Select a faculty member', matches.map(item => ({
                        value: item.id, label: [item.name, item.id].filter(Boolean).join(' | '),
                    })));
                    get('match-wrap').hidden = false;
                }
            } catch (error) {
                if (version === searchVersion) status.textContent = error.message;
            }
        }, 300);
    }

    function renderSubjects() {
        const search = get('subject-search').value.trim().toLowerCase();
        const subjects = week.subjects.filter(item => item.value === value || item.label.toLowerCase().includes(search));
        options(get('subject'), 'Select a subject', subjects, value);
        get('subject-code').value = value ? JSON.parse(value)[0] : '';
    }

    function renderSelection() {
        const list = get('slots');
        list.replaceChildren();
        get('slot-count').textContent = selected.size + (selected.size === 1 ? ' selected period' : ' selected periods');
        for (const [key, slot] of selected) {
            const item = document.createElement('li');
            item.textContent = [slot.date, slot.timing, slot.subject_name, slot.original].filter(Boolean).join(' · ') + ' ';
            const remove = document.createElement('button');
            remove.type = 'button';
            remove.textContent = 'Remove';
            remove.addEventListener('click', () => {
                selected.delete(key);
                periodsChanged();
            });
            item.append(remove);
            list.append(item);
        }
        for (const button of get('grid').querySelectorAll('[data-transfer-class]')) {
            button.setAttribute('aria-pressed', String(selected.has(tokenData(button.dataset.transferClass).key)));
        }
        refreshControls();
    }

    async function timetable(day) {
        week = await api(app.dataset.timetable, {empid: faculty.id, subject: value, week: day, workflow: '1',
            edit: editing ? recordId : ''});
        renderSubjects();
        if (week.subject) get('grid').innerHTML = week.timetable;
        else get('grid').textContent = 'Choose a subject to see its timetable.';
        for (const slot of week.slots) {
            const key = tokenData(slot.transfer_token).key;
            if (selected.has(key)) {
                const existing = selected.get(key);
                if (existing.date === slot.date) selected.set(key, slot);
            }
        }
        if (value && !week.has_available_slots) status.textContent = 'No eligible periods for this subject this week.';
        if (week.subject) {
            const [code, subject] = JSON.parse(value);
            const details = week.subject_details;
            facts(get('subject-info'), {'Subject': subject, 'Subject code': code, 'Semester': details.semester,
                'Section': details.section, 'Batch': details.batch, 'Branch or program': details.branch_code,
                'Academic year': details.academic_year});
        }
        filterSource();
        renderSelection();
    }

    function filterSource(changed = '') {
        let matches = week.slots.filter(slot => slot.source);
        const sourceKeys = {campus: 'campus', building: 'building', floor: 'floor_code', room: 'key'};
        let reset = false;
        get('source-filters').hidden = !matches.length;
        for (const name of sourceFields) {
            const input = get('source-' + name);
            const key = sourceKeys[name];
            const choices = Array.from(new Map(matches.map(({source}) => [source[key], {
                value: source[key],
                label: name === 'room' ? source.room_code + ' · ' + source.room_type_label : source[key],
            }])).values());
            const current = !reset && choices.some(choice => choice.value === input.value) ? input.value : '';
            const placeholders = {campus: 'All campuses', building: 'All buildings', floor: 'All floors', room: 'All classrooms'};
            options(input, placeholders[name],
                choices, current || (choices.length === 1 ? choices[0].value : ''));
            if (input.value) matches = matches.filter(slot => slot.source[key] === input.value);
            if (name === changed) reset = true;
        }
        const tokens = new Set(matches.map(slot => slot.transfer_token));
        for (const button of get('grid').querySelectorAll('[data-transfer-class]')) {
            button.hidden = !tokens.has(button.dataset.transferClass);
        }
        get('select-all').hidden = matches.length < 2;
        return matches;
    }

    function periodsChanged() {
        invalidateReview();
        if (selected.size && !fields.effective.value) {
            const first = Array.from(selected.values(), slot => slot.date).sort()[0];
            fields.effective.value = first < fields.effective.min ? fields.effective.min : first;
        }
        detailFields();
        renderSelection();
        updateRooms();
    }

    function uniqueOptions(items, key, label) {
        return Array.from(new Map(items.map(item => [item[key], item[label]])).entries(),
            ([value, label]) => ({value, label}));
    }

    function renderRooms() {
        const query = get('room-search').value.toLowerCase().trim();
        const list = get('rooms');
        list.replaceChildren();
        const matching = rooms.filter(item => item.campus === get('campus').value
            && (!get('building').value || item.building === get('building').value)
            && (!get('floor').value || item.floor === get('floor').value) && item.label.toLowerCase().includes(query));
        const more = get('more-rooms');
        const limitResults = !get('building').value && !get('floor').value && !query;
        const canExpand = limitResults && matching.length > initialRoomCount;
        more.hidden = !canExpand;
        more.setAttribute('aria-expanded', String(canExpand && showAllRooms));
        more.textContent = showAllRooms ? 'Show fewer classrooms' : 'Show more classrooms (' + (matching.length - initialRoomCount) + ')';
        const visible = canExpand && !showAllRooms ? matching.slice(0, initialRoomCount) : matching;
        for (const item of visible) {
            const button = document.createElement('button');
            button.type = 'button';
            button.className = 'rt-room';
            button.dataset.state = item.state;
            button.disabled = item.state !== 'Available' && !item.can_transfer_available;
            button.setAttribute('aria-pressed', String(room?.key === item.key));
            const title = document.createElement('strong');
            title.textContent = 'Room ' + item.code;
            const description = document.createElement('span');
            description.textContent = [item.building_label, 'Floor ' + item.floor, item.type,
                item.capacity == null ? '' : item.capacity + ' seats', item.campus].filter(Boolean).join(' · ');
            const state = document.createElement('strong');
            state.textContent = (item.can_transfer_available ? 'Partially booked' : item.state) + (item.state === 'Partially available'
                ? ' · ' + item.available_periods + ' of ' + item.total_periods + ' periods' : '');
            button.append(title, description, state);
            button.title = item.conflicts.join('\n') || item.label;
            if (item.conflicts.length) {
                const conflict = document.createElement('small');
                conflict.textContent = item.conflicts[0];
                button.append(conflict);
            }
            button.addEventListener('click', () => {
                if (room?.key === item.key) return;
                room = item;
                preferredRoom = item.key;
                invalidateReview();
                list.querySelector('[aria-pressed="true"]')?.setAttribute('aria-pressed', 'false');
                button.setAttribute('aria-pressed', 'true');
                previewRoom();
                refreshControls();
            });
            list.append(button);
        }
        if (!matching.length) list.textContent = 'No classrooms match these filters.';
    }

    function floors() {
        const matching = rooms.filter(item => item.campus === get('campus').value &&
            (!get('building').value || item.building === get('building').value));
        options(get('floor'), 'All floors', uniqueOptions(matching, 'floor', 'floor'));
        renderRooms();
    }

    function buildings() {
        const matching = rooms.filter(item => item.campus === get('campus').value);
        const choices = uniqueOptions(matching, 'building', 'building_label');
        options(get('building'), 'All buildings', choices,
            choices.some(item => item.value === get('building').value) ? get('building').value : '');
        floors();
    }

    function previewRoom() {
        get('preview').hidden = !room;
        get('selected-room').hidden = !room;
        if (!room) return;
        get('selected-room').textContent = 'Destination: ' + room.label;
        if (room.can_transfer_available) {
            get('selected-room').textContent += ' · ' + room.available_periods + ' of ' + room.total_periods +
                ' requested periods can move. Booked periods stay in their current rooms.';
        }
        const weeks = Array.from(new Set(Array.from(selected.values(), slot => slot.date))).sort();
        options(get('preview-week'), 'Select a date', weeks.map(day => ({value: day, label: day})), weeks[0]);
        if (get('preview').open) previewWeek();
    }

    function previewWeek() {
        const day = get('preview-week').value;
        if (!day || !room) return;
        const dateSlots = Array.from(selected.values()).filter(slot => slot.date === day);
        get('preview-periods').textContent = 'Requested transfer periods: ' + dateSlots.map(slot => slot.timing || slot.date).join(', ');
        const url = new URL(app.dataset.preview, location.href);
        url.search = new URLSearchParams({room: room.key, date: day, timetable_popup: '1',
            transfer_preview: dateSlots.map(slot => slot.exact || '').filter(Boolean).join(',')});
        get('preview-frame').src = url;
    }

    function updateRooms() {
        clearTimeout(roomTimer);
        const version = ++roomVersion;
        const message = get('room-status');
        const results = get('room-results');
        const retry = get('room-retry');
        results.hidden = retry.hidden = true;
        roomsReady = false;
        refreshControls();
        const start = fields.effective.value;
        const type = fields.type.value;
        if (!fields.seats.validity.valid) {
            message.textContent = 'Enter a valid number of required seats.';
            return;
        }
        if (!faculty || !selected.size || !start || start < fields.effective.min ||
            !(type === 'permanent' || (type === 'temporary' && fields.end.value >= start))) {
            message.textContent = 'Select timetable periods and enter valid transfer dates to find available classrooms.';
            return;
        }
        message.textContent = 'Checking classroom availability for all affected dates…';
        const payload = {...draft('rooms'), check_range: true};
        roomTimer = setTimeout(async () => {
            try {
                const data = await api(app.dataset.request, null, payload);
                if (version !== roomVersion) return;
                rooms = data.rooms.filter(item => !item.has_maintenance);
                room = rooms.find(item => item.key === preferredRoom &&
                    (item.state === 'Available' || item.can_transfer_available));
                preferredRoom = room?.key || '';
                const campuses = uniqueOptions(rooms, 'campus', 'campus');
                const campus = [room?.campus, get('campus').value, faculty.campus]
                    .map(name => campuses.find(item => item.value.toLowerCase() === name?.toLowerCase())?.value)
                    .find(Boolean) || campuses[0]?.value;
                options(get('campus'), 'Select campus', campuses, campus || '');
                buildings();
                previewRoom();
                results.hidden = false;
                roomsReady = true;
                message.textContent = rooms.some(item => item.state === 'Available' || item.can_transfer_available)
                    ? 'Choose a classroom. Partially booked rooms can be used for their available periods.'
                    : 'No classroom is available for the selected periods. Adjust the dates or timetable periods.';
            } catch (error) {
                if (version !== roomVersion) return;
                message.textContent = error.message;
                retry.hidden = false;
            }
            refreshControls();
        }, 250);
    }

    function detailFields() {
        get('details-section').hidden = get('destination-section').hidden = !selected.size;
        get('modification-label').hidden = !editing;
        get('end-label').hidden = fields.type.value !== 'temporary';
        fields.end.min = fields.effective.value || fields.effective.min;
        get('other-label').hidden = fields.reason.value !== 'Other';
        get('date-help').textContent = fields.type.value === 'permanent'
            ? 'The new room applies to each selected weekly period through the end of its academic term.'
            : 'The new room applies to each selected weekly period within the date range.';
        refreshControls();
    }

    function renderReview(result) {
        const container = get('review');
        container.replaceChildren();
        const title = document.createElement('h3');
        title.textContent = 'Review and confirm';
        const factsList = document.createElement('dl');
        factsList.className = 'rt-facts rt-comparison';
        const saved = draft('review');
        facts(factsList, {
            'Faculty': result.faculty.name + ' | ' + result.faculty.id, 'Department': result.faculty.department,
            'Email': result.faculty.email, 'Phone': result.faculty.phone, 'Subject': result.subject,
            'Transfer type': saved.type === 'temporary' ? 'Temporary' : 'Permanent',
            'Effective from': saved.effective, 'Through': result.through, 'Reason': saved.other || saved.reason,
            'Remarks': saved.remarks,
            ...(saved.seats ? {'Seats required': saved.seats} : {}),
        });
        const periods = document.createElement('details');
        const heading = document.createElement('summary');
        heading.textContent = result.period_count + ' affected periods';
        periods.append(heading);
        const list = document.createElement('ul');
        for (const period of result.periods) {
            const item = document.createElement('li');
            item.textContent = [period.date, period.timing, period.original, period.section && 'Section ' + period.section,
                period.semester && 'Semester ' + period.semester, period.batch && 'Batch ' + period.batch].filter(Boolean).join(' · ');
            list.append(item);
        }
        periods.append(list);
        const confirmation = document.createElement('p');
        const comparison = document.createElement('div');
        comparison.className = 'rt-room-comparison';
        for (const [label, location] of [['Existing classrooms', result.original.join(' · ')],
            ['New classroom', result.destination]]) {
            const item = document.createElement('dl');
            item.className = 'rt-facts';
            facts(item, {[label]: location});
            comparison.append(item);
        }
        confirmation.textContent = 'Are you sure you want to transfer the selected timetable allocation to the new classroom?';
        container.append(title, factsList, comparison, periods, confirmation);
        if (result.skipped?.length) {
            const warning = document.createElement('p');
            warning.textContent = 'These booked periods will stay in their current classrooms.';
            const skipped = document.createElement('ul');
            for (const period of result.skipped) {
                const item = document.createElement('li');
                item.textContent = period;
                skipped.append(item);
            }
            confirmation.before(warning, skipped);
        }
        const back = document.createElement('button');
        back.type = 'button';
        back.textContent = 'Back to transfer details';
        back.addEventListener('click', () => fields.type.focus());
        container.append(back);
        container.hidden = false;
        container.focus();
    }

    function selectTab(id, updateAddress = false) {
        const current = tabs.find(tab => tab.getAttribute('aria-controls') === (id || app.dataset.defaultPanel)) || tabs[0];
        for (const tab of tabs) {
            const active = tab === current;
            tab.setAttribute('aria-selected', String(active));
            tab.tabIndex = active ? 0 : -1;
            document.getElementById(tab.getAttribute('aria-controls')).hidden = !active;
        }
        if (updateAddress && location.hash !== current.hash) history.pushState(null, '', current.hash);
        return current;
    }

    for (const tab of tabs) {
        tab.addEventListener('click', event => {
            event.preventDefault();
            selectTab(tab.hash.slice(1), true);
        });
        tab.addEventListener('keydown', event => {
            const index = tabs.indexOf(tab);
            const next = {
                ArrowLeft: (index + tabs.length - 1) % tabs.length,
                ArrowRight: (index + 1) % tabs.length, Home: 0, End: tabs.length - 1,
            }[event.key];
            if (next === undefined) return;
            event.preventDefault();
            selectTab(tabs[next].hash.slice(1), true).focus();
        });
    }
    addEventListener('hashchange', () => selectTab(location.hash.slice(1)));
    selectTab(location.hash.slice(1));
    refreshControls();

    function openWizard() {
        selectTab('rt-wizard', true);
        get('wizard-title').focus();
    }

    function reloadSection(section) {
        location.hash = section;
        location.reload();
    }

    get('new').addEventListener('click', () => {
        if (busy) return;
        clearTimeout(searchTimer);
        searchVersion++;
        form.reset();
        showAllRooms = false;
        faculty = week = undefined;
        recordId = null;
        editing = false;
        get('wizard-title').textContent = 'New Room Transfer';
        value = '';
        status.textContent = '';
        get('faculty').hidden = true;
        get('subject-info').hidden = true;
        get('match-wrap').hidden = true;
        get('subject-section').hidden = true;
        get('timetable-section').hidden = true;
        clearSelection();
        detailFields();
        openWizard();
        get('employee').focus();
    });
    get('lookup').addEventListener('click', search);
    get('employee').addEventListener('keydown', event => {
        if (event.key === 'Enter') { event.preventDefault(); search(); }
    });
    get('employee').addEventListener('input', () => {
        clearTimeout(searchTimer);
        searchVersion++;
        faculty = undefined;
        value = '';
        get('faculty').hidden = true;
        get('match-wrap').hidden = true;
        get('subject-info').hidden = true;
        get('subject-section').hidden = true;
        get('timetable-section').hidden = true;
        clearSelection();
        detailFields();
        const query = get('employee').value.trim();
        if (query.length >= 2) suggest(query);
    });
    get('matches').addEventListener('change', () => {
        if (get('matches').value) run('Loading faculty…', () => lookup(get('matches').value));
    });
    get('subject-search').addEventListener('input', renderSubjects);
    get('subject').addEventListener('change', () => {
        value = get('subject').value;
        get('subject-code').value = value ? JSON.parse(value)[0] : '';
        get('subject-info').hidden = true;
        get('grid').textContent = value ? 'Loading timetable…' : 'Choose a subject to see its timetable.';
        get('source-filters').hidden = true;
        get('select-all').hidden = true;
        clearSelection();
        detailFields();
        if (value) run('Loading subject details…', async () => {
            try {
                await timetable(week.week);
            } catch (error) {
                get('grid').textContent = error.message + ' Use the week controls to retry.';
                throw error;
            }
        });
    });
    get('wizard').addEventListener('click', event => {
        const direction = event.target.dataset.week;
        if (direction && faculty) run('Loading timetable…', () => timetable(week?.[direction]));
    });
    get('grid').addEventListener('click', event => {
        const button = event.target.closest('[data-transfer-class]');
        if (!button || busy) return;
        const token = button.dataset.transferClass;
        const key = tokenData(token).key;
        if (selected.has(key)) selected.delete(key);
        else selected.set(key, week.slots.find(slot => slot.transfer_token === token));
        periodsChanged();
    });
    for (const name of sourceFields) {
        get('source-' + name).addEventListener('change', () => filterSource(name));
    }
    get('select-all').addEventListener('click', () => {
        for (const slot of filterSource()) selected.set(tokenData(slot.transfer_token).key, slot);
        periodsChanged();
    });
    get('campus').addEventListener('change', () => {
        showAllRooms = false;
        buildings();
    });
    get('building').addEventListener('change', floors);
    get('floor').addEventListener('change', renderRooms);
    get('room-search').addEventListener('input', renderRooms);
    get('more-rooms').addEventListener('click', () => {
        showAllRooms = !showAllRooms;
        renderRooms();
    });
    get('preview-week').addEventListener('change', previewWeek);
    get('preview').addEventListener('toggle', () => {
        if (get('preview').open) previewWeek();
    });
    get('room-retry').addEventListener('click', () => updateRooms());
    form.addEventListener('input', event => {
        const field = event.target.name;
        const availabilityChanged = ['type', 'effective', 'end', 'seats'].includes(field);
        if (!availabilityChanged && !['reason', 'other', 'remarks', 'modification_reason'].includes(field)) return;
        invalidateReview();
        if (field === 'type' && fields.type.value === 'temporary' && !fields.end.value) {
            fields.end.value = [fields.effective.value, ...Array.from(selected.values(), slot => slot.date)].sort().at(-1);
        }
        detailFields();
        if (availabilityChanged) updateRooms();
    });
    detailFields();

    form.addEventListener('submit', event => {
        event.preventDefault();
        if (get('continue').disabled) return;
        run(reviewed ? 'Confirming transfer…' : 'Checking transfer…', async () => {
            if (reviewed) {
                let result;
                try {
                    result = await api(app.dataset.request, null, {...reviewed, action: editing ? 'edit' : 'confirm'});
                } catch (error) {
                    invalidateReview();
                    throw error;
                }
                if (window.Swal) await Swal.fire({icon: 'success', title: editing ? 'Transfer updated' : 'Room transfer saved', text: result.reference});
                location.href = app.dataset.manage;
                return;
            }
            const payload = draft(editing ? 'review_edit' : 'review');
            const result = await api(app.dataset.request, null, payload);
            recordId = result.id;
            reviewed = {...payload, id: recordId};
            if (editing) reviewed.edit_review = result.edit_review;
            renderReview(result);
        });
    });

    get('save').addEventListener('click', () => run('Saving draft…', async () => {
        const response = await api(app.dataset.request, null, draft('draft'));
        recordId = response.id;
        status.textContent = 'Draft saved. You can resume it from Pending and Draft Transfers.';
        reloadSection('rt-drafts');
    }));
    get('cancel').addEventListener('click', () => run('Cancelling transfer…', async () => {
        if (editing) {
            location.href = app.dataset.manage;
            return;
        }
        if (recordId) {
            if (!window.confirm('Cancel this saved transfer?')) return;
            await api(app.dataset.request, null, draft('cancel'));
            reloadSection('rt-drafts');
        } else selectTab('rt-drafts', true).focus();
    }));

    get('drafts').addEventListener('click', async event => {
        const resume = Number(event.target.dataset.resume);
        const cancel = Number(event.target.dataset.cancel);
        if (cancel) {
            if (window.confirm('Cancel this saved transfer?')) {
                const draftStatus = get('draft-status');
                event.target.disabled = true;
                draftStatus.textContent = 'Cancelling transfer…';
                try {
                    await api(app.dataset.request, null, {action: 'cancel', id: cancel});
                    reloadSection('rt-drafts');
                } catch (error) {
                    draftStatus.textContent = error.message;
                    event.target.disabled = false;
                }
            }
        } else if (resume) loadSaved(resume);
    });

    function loadSaved(id, mode = '') {
        if (busy) return;
        openWizard();
        run('Loading saved transfer…', async () => {
            const saved = JSON.parse(document.getElementById(String(id)).textContent);
            clearTimeout(searchTimer);
            searchVersion++;
            form.reset();
            clearSelection();
            faculty = week = undefined;
            for (const name of ['faculty', 'subject-info', 'subject-section', 'timetable-section', 'match-wrap']) {
                get(name).hidden = true;
            }
            recordId = id;
            editing = Boolean(mode);
            get('wizard-title').textContent = mode || 'Continue Room Transfer';
            for (const key of ['type', 'effective', 'end', 'reason', 'other', 'remarks', 'seats']) fields[key].value = saved[key] || '';
            if (editing && fields.effective.value < fields.effective.min) fields.effective.value = fields.effective.min;
            get('employee').value = saved.empid;
            value = saved.subject;
            preferredRoom = saved.room || '';
            for (const token of saved.slots) {
                const info = tokenData(token);
                selected.set(info.key, {transfer_token: token, date: info.date, subject_name: info.subject[1]});
            }
            detailFields();
            if (saved.empid) {
                await lookup(saved.empid);
                if (value) await timetable(editing && saved.week < fields.effective.min ? fields.effective.value : saved.week);
            }
            updateRooms();
        }).then(() => {
            if (mode === 'Reschedule Transfer') fields.effective.focus();
        });
    }

    const cancelDialog = get('cancel-dialog');
    const cancelForm = get('cancel-form');
    let cancelId;
    const filterForm = get('history').querySelector('.cm-filters');
    filterForm.addEventListener('submit', () => {
        filterForm.setAttribute('aria-busy', 'true');
        get('management-status').textContent = 'Filtering transfers…';
    });
    get('history').addEventListener('click', event => {
        const {manageEdit, reschedule, manageCancel} = event.target.dataset;
        if (manageEdit || reschedule) loadSaved(Number(manageEdit || reschedule), reschedule ? 'Reschedule Transfer' : 'Edit Transfer');
        else if (manageCancel) {
            cancelId = Number(manageCancel);
            cancelForm.reset();
            get('cancel-status').textContent = '';
            cancelDialog.showModal();
        }
    });
    get('keep-transfer').addEventListener('click', () => cancelDialog.close());
    cancelForm.addEventListener('submit', async event => {
        event.preventDefault();
        const submit = cancelForm.querySelector('[type="submit"]');
        const message = get('cancel-status');
        submit.disabled = true;
        message.textContent = 'Checking and restoring original classrooms…';
        try {
            await api(app.dataset.request, null, {
                action: 'cancel', id: cancelId, modification_reason: cancelForm.elements.reason.value,
            });
            location.reload();
        } catch (error) {
            message.textContent = error.message;
            submit.disabled = false;
        }
    });
})();
