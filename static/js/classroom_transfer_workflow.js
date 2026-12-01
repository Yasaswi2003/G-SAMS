(() => {
    const app = document.getElementById('ct-workflow');
    const get = name => document.getElementById('rt-' + name);
    const form = get('form');
    const fields = form.elements;
    const status = get('status');
    const tabs = Array.from(app.querySelectorAll('[role="tab"]'));
    const selected = new Map();
    let step = 1;
    let recordId = null;
    let faculty;
    let week;
    let value = '';
    let rooms = [];
    let room;
    let busy = false;
    let requestData;
    let searchTimer;
    let searchVersion = 0;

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
            week: week?.week || '', room: room?.key || '', slots: Array.from(selected.values(), slot => slot.transfer_token),
        };
        for (const key of ['type', 'effective', 'end', 'reason', 'other', 'remarks']) data[key] = fields[key].value;
        if (data.type !== 'temporary') data.end = '';
        if (data.reason !== 'Other') data.other = '';
        return data;
    }

    function refreshControls() {
        const valid = [false, !!faculty, !!value, !!selected.size, !!room,
            !!fields.type.value && !!fields.effective.value && !!fields.reason.value
            && (fields.type.value !== 'temporary' || !!fields.end.value)
            && (fields.reason.value !== 'Other' || !!fields.other.value.trim()),
            !!requestData];
        get('continue').disabled = busy || !valid[step];
        get('continue').textContent = step === 6 ? 'Confirm Transfer' : 'Continue';
        get('back').disabled = busy || step === 1;
        get('save').disabled = busy;
        get('cancel').disabled = busy;
    }

    async function run(message, work) {
        if (busy) return;
        busy = true;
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
            form.setAttribute('aria-busy', 'false');
            refreshControls();
        }
    }

    function showStep(next) {
        step = next;
        for (const section of form.querySelectorAll('[data-step]')) section.hidden = Number(section.dataset.step) !== step;
        get('wizard').querySelectorAll('.rt-steps li').forEach((item, index) => {
            item.classList.toggle('rt-complete', index + 1 < step);
            if (index + 1 === step) item.setAttribute('aria-current', 'step');
            else item.removeAttribute('aria-current');
        });
        refreshControls();
    }

    function clearSelection() {
        selected.clear();
        room = undefined;
        requestData = undefined;
        renderSelection();
    }

    async function lookup(id) {
        const data = await api(app.dataset.timetable, {empid: id});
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
                if (version !== searchVersion || step !== 1 || busy) return;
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
                room = undefined;
                renderSelection();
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
        week = await api(app.dataset.timetable, {empid: faculty.id, subject: value, week: day, workflow: '1'});
        get('week-range').textContent = week.range;
        get('grid').innerHTML = week.timetable;
        for (const slot of week.slots) {
            const key = tokenData(slot.transfer_token).key;
            if (selected.has(key)) {
                const existing = selected.get(key);
                if (existing.date === slot.date) selected.set(key, slot);
            }
        }
        if (!week.has_available_slots) status.textContent = 'No eligible periods for this subject this week.';
        if (week.subject) {
            const [code, subject] = JSON.parse(value);
            const details = week.subject_details;
            facts(get('subject-info'), {'Subject': subject, 'Subject code': code, 'Semester': details.semester,
                'Section': details.section, 'Batch': details.batch, 'Branch or program': details.branch_code,
                'Academic year': details.academic_year});
        }
        renderSelection();
    }

    function uniqueOptions(items, key, label) {
        return Array.from(new Map(items.map(item => [item[key], item[label]])).entries(),
            ([value, label]) => ({value, label}));
    }

    function renderRooms() {
        const query = get('room-search').value.toLowerCase().trim();
        const list = get('rooms');
        list.replaceChildren();
        const matching = rooms.filter(item => (!get('building').value || item.building === get('building').value)
            && (!get('floor').value || item.floor === get('floor').value) && item.label.toLowerCase().includes(query));
        for (const item of matching) {
            const button = document.createElement('button');
            button.type = 'button';
            button.className = 'rt-room';
            button.dataset.state = item.state;
            button.disabled = item.state !== 'Available';
            button.setAttribute('aria-pressed', String(room?.key === item.key));
            const title = document.createElement('strong');
            title.textContent = 'Room ' + item.code;
            const description = document.createElement('span');
            description.textContent = [item.building_label, 'Floor ' + item.floor, item.type,
                item.capacity == null ? '' : item.capacity + ' seats', faculty.campus].filter(Boolean).join(' · ');
            const state = document.createElement('strong');
            state.textContent = item.state + (item.state === 'Partially available'
                ? ' · ' + item.available_periods + ' of ' + item.total_periods + ' periods' : '');
            button.append(title, description, state);
            button.addEventListener('click', () => {
                room = item;
                renderRooms();
                previewRoom();
                refreshControls();
            });
            list.append(button);
        }
        if (!matching.length) list.textContent = 'No classrooms match these filters.';
    }

    function floors() {
        const matching = rooms.filter(item => !get('building').value || item.building === get('building').value);
        options(get('floor'), 'All floors', uniqueOptions(matching, 'floor', 'floor'));
        renderRooms();
    }

    function previewRoom() {
        get('preview').hidden = !room;
        if (!room) return;
        const weeks = Array.from(new Set(Array.from(selected.values(), slot => slot.date))).sort();
        options(get('preview-week'), 'Select a date', weeks.map(day => ({value: day, label: day})), weeks[0]);
        previewWeek();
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

    async function loadRooms(preferredRoom, checkRange = false) {
        const data = await api(app.dataset.request, null, {...draft('rooms'), check_range: checkRange});
        rooms = data.rooms;
        get('campus').value = faculty.campus;
        room = rooms.find(item => item.key === preferredRoom && item.state === 'Available');
        options(get('building'), 'All buildings', uniqueOptions(rooms, 'building', 'building_label'));
        floors();
        previewRoom();
        if (!rooms.some(item => item.state === 'Available')) {
            status.textContent = 'No classroom is available for every selected period. Return to the timetable to change your selection.';
        }
    }

    function detailFields() {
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
    }

    function selectTab(id, updateAddress = false) {
        const current = tabs.find(tab => tab.getAttribute('aria-controls') === id) || tabs[0];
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
        form.reset();
        faculty = week = room = requestData = undefined;
        recordId = null;
        value = '';
        status.textContent = '';
        get('faculty').hidden = true;
        get('subject-info').hidden = true;
        get('match-wrap').hidden = true;
        clearSelection();
        showStep(1);
        openWizard();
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
        clearSelection();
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
        clearSelection();
        if (value) run('Loading subject details…', () => timetable(week?.week));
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
        room = undefined;
        renderSelection();
    });
    get('building').addEventListener('change', floors);
    get('floor').addEventListener('change', renderRooms);
    get('room-search').addEventListener('input', renderRooms);
    get('preview-week').addEventListener('change', previewWeek);
    form.addEventListener('input', detailFields);
    get('back').addEventListener('click', () => {
        const start = fields.effective.value;
        const validRange = start && start >= fields.effective.min && (fields.type.value === 'permanent'
            || (fields.type.value === 'temporary' && fields.end.value >= start));
        if (step === 5 && validRange) {
            showStep(4);
            run('Checking all dates for eligible classrooms…', () => loadRooms(room?.key, true));
        } else showStep(step - 1);
    });

    form.addEventListener('submit', event => {
        event.preventDefault();
        if (get('continue').disabled) return;
        run(step === 6 ? 'Confirming transfer…' : 'Validating selection…', async () => {
            switch (step) {
                case 1: renderSubjects(); break;
                case 2: await timetable(week.week); break;
                case 3: await loadRooms(room?.key); break;
                case 4:
                    if (!fields.effective.value) fields.effective.value = Array.from(selected.values(), slot => slot.date).sort()[0];
                    detailFields();
                    break;
                case 5:
                    requestData = await api(app.dataset.request, null, draft('review'));
                    recordId = requestData.id;
                    renderReview(requestData);
                    break;
                case 6: {
                    const result = await api(app.dataset.request, null, draft('confirm'));
                    if (window.Swal) await Swal.fire({icon: 'success', title: 'Room transfer completed', text: result.reference});
                    reloadSection('rt-history');
                    return;
                }
            }
            showStep(step + 1);
        });
    });

    get('save').addEventListener('click', () => run('Saving draft…', async () => {
        const response = await api(app.dataset.request, null, draft('draft'));
        recordId = response.id;
        status.textContent = 'Draft saved. You can resume it from Pending and Draft Transfers.';
        reloadSection('rt-drafts');
    }));
    get('cancel').addEventListener('click', () => run('Cancelling transfer…', async () => {
        if (recordId || get('employee').value.trim()) {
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
        } else if (resume) {
            openWizard();
            run('Loading saved transfer…', async () => {
                const saved = JSON.parse(document.getElementById(String(resume)).textContent);
                form.reset();
                clearSelection();
                faculty = week = undefined;
                get('faculty').hidden = true;
                get('subject-info').hidden = true;
                recordId = resume;
                for (const key of ['type', 'effective', 'end', 'reason', 'other', 'remarks']) fields[key].value = saved[key] || '';
                get('employee').value = saved.empid;
                value = saved.subject;
                for (const token of saved.slots) {
                    const info = tokenData(token);
                    selected.set(info.key, {transfer_token: token, date: info.date, subject_name: info.subject[1]});
                }
                showStep(1);
                if (saved.empid) {
                    await lookup(saved.empid);
                    if (value) {
                        await timetable(saved.week);
                        showStep(selected.size ? 3 : 2);
                        if (selected.size && saved.room) {
                            await loadRooms(saved.room);
                            showStep(room ? 5 : 4);
                        }
                    } else showStep(2);
                }
            });
        }
    });
})();
