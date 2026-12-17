(() => {
    const page = document.getElementById('room-transfer');
    const get = id => document.getElementById('ct-' + id);
    const facultyForm = get('faculty');
    const {empid, faculty, email, phone, subject} = facultyForm.elements;
    const grid = get('grid');
    const picker = get('picker');
    const destination = get('destination');
    const {building, floor, category, purpose} = destination.elements;
    let weekData;
    let loadedEmployee = '';
    let timetableRequest;
    let roomRequest;
    let roomSelectionRequest;
    let details;
    let selectedRoom;
    let classToken;
    let facultyTimer;
    let facultyRequest;
    let activeSuggestion = -1;
    const results = get('faculty-results');
    const searchStatus = get('faculty-search-status');

    async function request(path, params = {}, options = {}) {
        const url = new URL(path, location.href);
        Object.entries(params).forEach(([name, value]) => {
            if (value) url.searchParams.set(name, value);
        });
        const response = await fetch(url, {...options, headers: {
            Accept: 'application/json', ...options.headers,
        }});
        const data = await response.json().catch(() => null);
        if (!response.ok || !data) {
            throw new Error(data?.error || 'The request could not be completed. Reload and try again.');
        }
        return data;
    }

    function setOptions(select, placeholder, entries) {
        select.replaceChildren(new Option(placeholder, ''),
            ...entries.map(({label, value}) => new Option(label, value)));
    }

    function showError(error) {
        if (window.Swal) return Swal.fire({icon: 'error', title: 'Room transfer', text: error.message});
        window.alert(error.message);
    }

    function closeSuggestions() {
        clearTimeout(facultyTimer);
        facultyRequest?.abort();
        results.hidden = true;
        results.replaceChildren();
        activeSuggestion = -1;
        searchStatus.textContent = '';
        empid.setAttribute('aria-expanded', 'false');
        empid.removeAttribute('aria-activedescendant');
    }

    function selectFaculty(id) {
        closeSuggestions();
        empid.value = id;
        loadTimetable();
    }

    function highlightSuggestion(index) {
        activeSuggestion = index;
        Array.from(results.children).forEach((entry, position) => {
            entry.setAttribute('aria-selected', String(position === index));
        });
        const entry = results.children[index];
        empid.setAttribute('aria-activedescendant', entry.id);
        entry.scrollIntoView({block: 'nearest'});
    }

    async function suggestFaculty(query) {
        const controller = new AbortController();
        facultyRequest = controller;
        try {
            const data = await request(page.dataset.facultyUrl, {q: query}, {signal: controller.signal});
            if (controller.signal.aborted) return;
            const exact = data.results.find(({id}) => id.toUpperCase() === query.toUpperCase());
            const uniqueName = data.results.length === 1
                && data.results[0].name.toUpperCase() === query.toUpperCase() ? data.results[0] : null;
            if (exact || uniqueName) {
                selectFaculty((exact || uniqueName).id);
                return;
            }
            data.results.forEach(({id, name}, index) => {
                const entry = document.createElement('li');
                entry.id = 'ct-faculty-option-' + index;
                entry.dataset.employeeId = id;
                entry.setAttribute('role', 'option');
                entry.setAttribute('aria-selected', 'false');
                entry.textContent = name ? name + ' | ' + id : id;
                results.append(entry);
            });
            results.hidden = !data.results.length;
            empid.setAttribute('aria-expanded', String(!results.hidden));
            searchStatus.textContent = results.hidden ? 'No matching faculty.' : '';
        } catch (error) {
            if (error.name !== 'AbortError') searchStatus.textContent = error.message;
        }
    }

    async function loadTimetable(week = '', chosenSubject = '', employeeOverride = '') {
        clearTimeout(facultyTimer);
        timetableRequest?.abort();
        const controller = new AbortController();
        timetableRequest = controller;
        const status = get('timetable-status');
        const employee = (employeeOverride || empid.value).trim();
        subject.disabled = true;
        grid.inert = Boolean(loadedEmployee && employee !== loadedEmployee);
        grid.setAttribute('aria-busy', 'true');
        get('week').querySelectorAll('button[data-week]').forEach(button => { button.disabled = true; });
        status.textContent = employee ? 'Loading faculty timetable…' : '';
        if (!employee) {
            grid.inert = false;
            grid.removeAttribute('aria-busy');
            get('week').querySelectorAll('button[data-week]').forEach(button => { button.disabled = false; });
            return;
        }

        try {
            const data = await request(page.dataset.timetableUrl, {
                empid: employee, week, subject: chosenSubject,
            }, {signal: controller.signal});
            if (controller.signal.aborted) return;
            data.requestedSubject = chosenSubject;
            weekData = data;
            loadedEmployee = employee;
            empid.value = employee;
            faculty.value = data.faculty.name;
            email.value = data.faculty.email;
            phone.value = data.faculty.phone;
            setOptions(subject, 'Select a subject', data.subjects);
            subject.value = data.subject;
            subject.disabled = !data.subjects.length;
            get('week').hidden = false;
            get('week-range').textContent = data.range;
            grid.innerHTML = data.timetable;
            grid.inert = false;
            grid.removeAttribute('aria-busy');
            get('week').querySelectorAll('button[data-week]').forEach(button => { button.disabled = false; });
            status.textContent = data.timetable
                ? (data.has_available_slots ? '' : 'No classes can be transferred this week.')
                : !data.subjects.length
                ? 'No subjects are scheduled for this faculty member this week.'
                : chosenSubject && !data.subject ? 'The selected subject is not scheduled this week.'
                    : 'Select a subject to view its timetable.';
        } catch (error) {
            if (error.name === 'AbortError') return;
            grid.inert = false;
            grid.removeAttribute('aria-busy');
            get('week').querySelectorAll('button[data-week]').forEach(button => { button.disabled = false; });
            if (loadedEmployee) empid.value = loadedEmployee;
            status.textContent = error.message;
            showError(error);
        }
    }

    empid.addEventListener('input', () => {
        timetableRequest?.abort();
        closeSuggestions();
        const query = empid.value.trim();
        const searchingForDifferentFaculty = Boolean(loadedEmployee && query && query !== loadedEmployee);
        grid.inert = searchingForDifferentFaculty;
        get('week').querySelectorAll('button[data-week]').forEach(button => { button.disabled = searchingForDifferentFaculty; });
        get('timetable-status').textContent = searchingForDifferentFaculty
            ? 'Select a matching faculty to load their timetable.' : '';
        if (query.length >= 2) facultyTimer = setTimeout(() => suggestFaculty(query), 250);
    });
    empid.addEventListener('keydown', event => {
        if (event.key === 'Escape') {
            closeSuggestions();
        } else if (!results.hidden && ['ArrowDown', 'ArrowUp'].includes(event.key)) {
            event.preventDefault();
            const count = results.children.length;
            const next = activeSuggestion < 0 ? (event.key === 'ArrowDown' ? 0 : count - 1)
                : (activeSuggestion + (event.key === 'ArrowDown' ? 1 : -1) + count) % count;
            highlightSuggestion(next);
        } else if (event.key === 'Enter' && !results.hidden && activeSuggestion >= 0) {
            event.preventDefault();
            selectFaculty(results.children[activeSuggestion].dataset.employeeId);
        }
    });
    results.addEventListener('pointerdown', event => event.preventDefault());
    results.addEventListener('click', event => {
        const option = event.target.closest('[data-employee-id]');
        if (option) selectFaculty(option.dataset.employeeId);
    });
    empid.addEventListener('blur', closeSuggestions);
    facultyForm.addEventListener('submit', event => {
        event.preventDefault();
        closeSuggestions();
        loadTimetable();
    });
    subject.addEventListener('change', () => loadTimetable(weekData.week, subject.value));
    get('week').addEventListener('click', event => {
        const direction = event.target.dataset.week;
        if (direction && weekData && loadedEmployee) loadTimetable(weekData[direction], subject.value || weekData.requestedSubject, loadedEmployee);
    });

    function chooseRoom(room) {
        selectedRoom = room;
        get('proposed').textContent = room?.label || 'Select a classroom';
        get('verified').hidden = !room;
        get('purpose').hidden = !room;
        purpose.disabled = !room;
        get('review').disabled = !room || !purpose.value.trim();
        for (const button of get('rooms').querySelectorAll('button')) {
            button.setAttribute('aria-pressed', String(button.dataset.room === room?.key));
        }
    }

    function showRooms() {
        roomSelectionRequest?.abort();
        get('picker-status').textContent = '';
        const roomList = get('rooms');
        const unavailableList = get('unavailable-rooms');
        const unavailable = get('unavailable');
        roomList.replaceChildren();
        unavailableList.replaceChildren();
        unavailable.open = false;
        chooseRoom(null);
        get('room-group').hidden = !floor.value;
        if (!floor.value) return;
        const rooms = details.rooms.filter(room => room.building === building.value && room.floor === floor.value);
        const availableCount = rooms.filter(room => room.state === 'Available').length;
        const unavailableCount = rooms.length - availableCount;
        get('room-count').textContent = availableCount + ' available on Floor ' + floor.value;
        unavailable.hidden = !unavailableCount;
        get('unavailable-label').textContent = 'Show unavailable rooms (' + unavailableCount + ')';
        for (const room of rooms) {
            const button = document.createElement('button');
            const title = document.createElement('strong');
            const state = document.createElement('span');
            button.type = 'button';
            button.className = 'ct-room';
            button.dataset.state = room.state;
            button.dataset.room = room.key;
            button.disabled = room.state !== 'Available';
            button.setAttribute('aria-pressed', 'false');
            title.textContent = 'Room ' + room.code;
            state.textContent = room.state;
            button.append(title, state);
            if (button.disabled) unavailableList.append(button);
            else {
                button.addEventListener('click', () => checkRoom(room));
                roomList.append(button);
            }
        }
    }

    async function checkRoom(room) {
        roomSelectionRequest?.abort();
        const controller = new AbortController();
        roomSelectionRequest = controller;
        chooseRoom(null);
        const status = get('picker-status');
        status.textContent = 'Checking this classroom for the full class timing…';
        try {
            const result = await request(page.dataset.occurrenceUrl, {
                class: classToken, room: room.key,
            }, {signal: controller.signal});
            if (controller.signal.aborted) return;
            const current = result.rooms[0];
            if (current?.state !== 'Available') {
                room.state = current?.state || 'Unavailable';
                showRooms();
                status.textContent = 'This classroom is no longer available for the full class timing.';
                return;
            }
            get('time').textContent = result.timing;
            status.textContent = '';
            chooseRoom(current);
        } catch (error) {
            if (error.name !== 'AbortError') status.textContent = error.message;
        }
    }

    building.addEventListener('change', () => {
        const floors = [...new Set(details.rooms.filter(room => room.building === building.value
            && room.state === 'Available').map(room => room.floor))];
        setOptions(floor, 'Select a floor', floors.map(value => ({value, label: 'Floor ' + value})));
        if (floors.length === 1) floor.value = floors[0];
        floor.disabled = !building.value;
        showRooms();
    });
    floor.addEventListener('change', showRooms);
    category.addEventListener('change', () => {
        if (category.value && !purpose.value.trim()) purpose.value = category.value;
        get('review').disabled = !selectedRoom || !purpose.value.trim();
    });
    get('close').addEventListener('click', () => picker.close());
    picker.addEventListener('close', () => {
        roomRequest?.abort();
        roomSelectionRequest?.abort();
    });

    grid.addEventListener('click', async event => {
        const button = event.target.closest('[data-transfer-class]');
        if (!button) return;
        roomRequest?.abort();
        roomRequest = new AbortController();
        classToken = button.dataset.transferClass;
        destination.reset();
        destination.hidden = true;
        get('room-group').hidden = true;
        chooseRoom(null);
        get('picker-status').textContent = 'Checking classroom availability…';
        picker.showModal();
        try {
            details = await request(page.dataset.occurrenceUrl, {class: classToken}, {signal: roomRequest.signal});
            get('original').textContent = details.original;
            get('time').textContent = details.timing;
            get('class-subject').textContent = details.subject;
            const buildings = new Map(details.rooms.filter(room => room.state === 'Available')
                .map(room => [room.building, room.building_label]));
            if (!buildings.size) {
                get('picker-status').textContent = 'No classrooms are currently available for the full class timing.';
                return;
            }
            setOptions(building, 'Select a building', Array.from(buildings, ([value, label]) => ({value, label})));
            setOptions(floor, 'Select a floor', []);
            floor.disabled = true;
            get('picker-status').textContent = '';
            destination.hidden = false;
            if (buildings.size === 1) {
                building.value = buildings.keys().next().value;
                building.dispatchEvent(new Event('change'));
            }
            building.focus();
        } catch (error) {
            if (error.name === 'AbortError') return;
            picker.close();
            showError(error);
        }
    });

    function summary(rows) {
        const list = document.createElement('dl');
        list.className = 'ct-summary';
        for (const [label, value] of rows) {
            const term = document.createElement('dt');
            const definition = document.createElement('dd');
            term.textContent = label;
            definition.textContent = value;
            list.append(term, definition);
        }
        return list;
    }

    async function refreshHistory() {
        const response = await fetch(location.href);
        if (!response.ok) return;
        const updated = new DOMParser().parseFromString(await response.text(), 'text/html');
        const history = updated.getElementById('transfer-history');
        if (history) document.getElementById('transfer-history').replaceWith(history);
    }

    destination.addEventListener('submit', async event => {
        event.preventDefault();
        if (!selectedRoom) return;
        if (!purpose.value.trim()) {
            purpose.setCustomValidity('Enter a reason for this room transfer.');
            purpose.reportValidity();
            return;
        }
        const reason = category.value && !purpose.value.trim().startsWith(category.value)
            ? category.value + ': ' + purpose.value.trim() : purpose.value.trim();
        if (reason.length > 1000) {
            purpose.setCustomValidity('Keep the reason and explanation within 1,000 characters.');
            purpose.reportValidity();
            return;
        }
        const room = selectedRoom;
        const token = classToken;
        const currentWeek = weekData.week;
        const currentSubject = subject.value;
        const rows = [
            ['EMP ID', details.faculty.id], ['Faculty', details.faculty.name],
            ['Subject', details.subject], ['Original classroom', details.original],
            ['New classroom', room.label], ['Class timing', details.timing], ['Purpose', reason],
        ];
        picker.close();
        const confirmed = window.Swal
            ? (await Swal.fire({title: 'Confirm Room Transfer', html: summary(rows), icon: 'question',
                showCancelButton: true, confirmButtonText: 'Confirm Transfer', focusCancel: true})).isConfirmed
            : window.confirm('Confirm Room Transfer\n\n' + rows.map(row => row.join(': ')).join('\n'));
        if (!confirmed) {
            picker.showModal();
            return;
        }
        try {
            get('timetable-status').textContent = 'Saving room transfer…';
            const result = await request(page.dataset.occurrenceUrl, {}, {
                method: 'POST',
                headers: {'Content-Type': 'application/json',
                    'X-CSRFToken': facultyForm.elements.csrfmiddlewaretoken.value},
                body: JSON.stringify({class: token, room: room.key, purpose: reason}),
            });
            const title = 'Room Transfer Completed Successfully!';
            const locations = [['Original classroom', result.original], ['New classroom', result.destination]];
            if (window.Swal) Swal.fire({title, icon: 'success', html: summary(locations)});
            else window.alert(title + '\n' + locations.map(row => row.join(': ')).join('\n'));
            if (weekData?.week === currentWeek && subject.value === currentSubject) {
                loadTimetable(currentWeek, currentSubject);
            }
            refreshHistory().catch(() => {});
        } catch (error) {
            get('timetable-status').textContent = error.message;
            showError(error);
        }
    });
    purpose.addEventListener('input', () => {
        purpose.setCustomValidity('');
        get('review').disabled = !selectedRoom || !purpose.value.trim();
    });
    category.addEventListener('change', () => purpose.setCustomValidity(''));
})();
