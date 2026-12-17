(() => {
    const token = document.querySelector(':is(#transfer-history-csrf, #cuCsrfForm) [name="csrfmiddlewaretoken"]').value;
    const dialog = document.getElementById('cuTransferDetails');
    const content = dialog?.querySelector('[data-transfer-details-content]');
    const actions = dialog?.querySelector('[data-transfer-details-actions]');
    let detailsRequest;
    dialog?.addEventListener('close', () => {
        if (!dialog.open) detailsRequest?.abort();
    });

    function bindDetailTabs() {
        const tabs = [...content.querySelectorAll('[role="tab"]')];
        if (!tabs.length) return;
        function select(tab) {
            for (const item of tabs) {
                const active = item === tab;
                item.setAttribute('aria-selected', String(active));
                item.tabIndex = active ? 0 : -1;
                content.querySelector('#' + item.getAttribute('aria-controls')).hidden = !active;
            }
            actions.hidden = tab.id !== 'cuRoomTransferTab';
        }
        for (const [index, tab] of tabs.entries()) {
            tab.addEventListener('click', () => select(tab));
            tab.addEventListener('keydown', event => {
                const navigation = {ArrowLeft: tabs.at(index - 1), ArrowRight: tabs[(index + 1) % tabs.length],
                    Home: tabs[0], End: tabs.at(-1)};
                if (!Object.hasOwn(navigation, event.key)) return;
                event.preventDefault();
                const next = navigation[event.key];
                select(next);
                next.focus();
            });
        }
        select(tabs.find(tab => tab.id === 'cuRoomTransferTab') || tabs[0]);
    }
    content?.addEventListener('click', event => {
        const button = event.target.closest('[data-transfer-timetable]');
        if (!button) return;
        let timetable = document.getElementById('cuTransferTimetable');
        if (!timetable) {
            timetable = document.createElement('dialog');
            timetable.id = 'cuTransferTimetable';
            timetable.className = 'cu-transfer-timetable';
            timetable.setAttribute('aria-labelledby', 'cuTransferTimetableTitle');
            timetable.innerHTML = '<header class="cu-transfer-timetable-head"><h2 id="cuTransferTimetableTitle">Destination Timetable</h2><form method="dialog"><button type="submit" aria-label="Close destination timetable" autofocus><i class="bx bx-x" aria-hidden="true"></i></button></form></header><iframe title="Destination classroom timetable"></iframe>';
            document.body.append(timetable);
            timetable.addEventListener('close', () => timetable.querySelector('iframe').removeAttribute('src'));
        }
        timetable.querySelector('iframe').src = button.dataset.transferTimetable + '#transfer-focus';
        timetable.showModal();
    });
    const scroll = new URL(location.href).searchParams.get('history_scroll');
    if (scroll !== null && /^\d{1,9}$/.test(scroll)) {
        const restore = () => requestAnimationFrame(() =>
            window.scrollTo({top: Number(scroll), behavior: 'instant'}));
        if (document.readyState === 'complete') restore();
        else window.addEventListener('load', restore, {once: true});
    }
    const transferTimetable = document.getElementById('cuTransferHistoryTimetable');
    for (const link of document.querySelectorAll('[data-transfer-view]')) {
        link.addEventListener('click', () => {
            const url = new URL(link.href);
            const historyQuery = new URLSearchParams(url.searchParams.get('history_query'));
            historyQuery.set('history_scroll', String(Math.round(Math.max(0, window.scrollY))));
            historyQuery.delete('expanded');
            for (const entry of document.querySelectorAll('details[data-transfer-entry][open]')) {
                historyQuery.append('expanded', entry.id);
            }
            url.searchParams.set('history_query', historyQuery.toString());
            link.href = url.href;
        });
        link.addEventListener('click', event => {
            if (event.defaultPrevented || event.button !== 0 || event.ctrlKey || event.metaKey
                || event.shiftKey || event.altKey) return;
            event.preventDefault();
            const timetable = document.getElementById('cuTransferHistoryTimetable');
            const frame = timetable?.querySelector('iframe');
            if (!timetable || !frame) return;
            const room = link.dataset.transferRoom || new URL(link.href).searchParams.get('room');
            timetable.querySelector('[data-drawer-room]').textContent = room ? `Room ${room.split('|').at(-1)}` : 'Destination Timetable';
            frame.src = link.href + '#transfer-focus';
            timetable.showModal();
        });
    }
    transferTimetable?.querySelector('iframe')?.addEventListener('load', event => {
        event.currentTarget.contentDocument?.querySelector('.cu-popup-page')?.classList.add('cu-embedded-timetable');
    });
    transferTimetable?.querySelector('.cu-timetable-close')?.addEventListener('click', () => transferTimetable.close());
    transferTimetable?.addEventListener('close', () => transferTimetable.querySelector('iframe')?.removeAttribute('src'));
    for (const button of document.querySelectorAll('[data-transfer-details]')) {
        button.addEventListener('click', async () => {
            detailsRequest?.abort();
            const controller = new AbortController();
            detailsRequest = controller;
            dialog.querySelector('h2').textContent = 'Room Transfer Details';
            content.textContent = 'Loading transfer details…';
            actions.replaceChildren();
            dialog.showModal();
            try {
                const response = await fetch(button.dataset.transferDetails, {signal: controller.signal});
                if (!response.ok || response.redirected) throw new Error('Transfer details could not be loaded.');
                const markup = await response.text();
                if (!dialog.open || controller.signal.aborted) return;
                content.innerHTML = markup;
                const popupActions = content.querySelector('[data-transfer-popup-actions]');
                if (popupActions) actions.append(popupActions.content);
                bindDetailTabs();
            } catch (error) {
                if (error.name !== 'AbortError') content.textContent = error.message;
            }
        });
    }
    document.addEventListener('click', async event => {
            const button = event.target.closest('[data-withdraw-transfer]');
            if (!button || button.disabled) return;
            const fromDialog = dialog?.open && dialog.contains(button);
            const count = button.dataset.withdrawCount;
            button.disabled = true;
            if (fromDialog) dialog.close();
            const decision = await Swal.fire({
                title: count ? `Withdraw all ${count} eligible periods?` : 'Withdraw this room transfer?',
                text: count ? 'The periods will return to their original rooms if all those rooms are available.'
                    : 'This period will return to its original room if it is still available.',
                icon: 'warning',
                showCancelButton: true,
                confirmButtonText: 'Withdraw',
                cancelButtonText: 'Cancel',
            });
            if (!decision.isConfirmed) {
                button.disabled = false;
                if (fromDialog) dialog.showModal();
                return;
            }
            try {
                const response = await fetch(button.dataset.withdrawTransfer, {
                    method: 'POST', headers: {'X-CSRFToken': token},
                });
                const data = await response.json();
                if (!response.ok) throw new Error(data.error || 'The transfer could not be withdrawn.');
                await Swal.fire({title: 'Withdrawal successful', text: data.message, icon: 'success'});
                const entry = button.closest('[data-transfer-entry]');
                if (entry) {
                    const url = new URL(location.href);
                    url.searchParams.set('open', entry.id);
                    url.searchParams.set('history_scroll', String(Math.round(Math.max(0, window.scrollY))));
                    url.hash = '';
                    location.replace(url);
                } else {
                    const frame = window.frameElement?.closest('#cuTimetableModal');
                    if (frame) window.parent.dispatchEvent(new CustomEvent('room-transfer:saved', {detail: data.message}));
                    location.reload();
                }
            } catch (error) {
                await Swal.fire({title: 'Unable to withdraw', text: error.message, icon: 'error'});
                button.disabled = false;
                if (fromDialog) dialog.showModal();
            }
    });
})();
