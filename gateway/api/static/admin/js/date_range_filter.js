// "Active between" dates of the Job changelist: a Start and an End, both optional, each picked in
// a small popup that sits next to the search box.
//
// The popup only asks for a day. The time stays out of sight (a Start date means the beginning of
// that day, an End date means the end of it) unless "Set time" is pressed. OK sets the date and
// Clear empties it; neither reloads the list, the Search button does that. A date left empty does
// not filter, and its button says so. The value travels as "YYYY-MM-DD" or "YYYY-MM-DDTHH:MM".
//
// This is a file of its own because the project's Content Security Policy forbids inline scripts.
(function () {
    const MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"];
    const DAYS = ["Mo", "Tu", "We", "Th", "Fr", "Sa", "Su"];
    let popup = null;

    function pad(n) {
        return String(n).padStart(2, "0");
    }

    function iso(y, m, d) {
        return y + "-" + pad(m + 1) + "-" + pad(d);
    }

    // "2026-12-01" or "2026-12-01T09:30" into its parts; null when it is not one of those
    function parse(value) {
        const match = /^(\d{4})-(\d{2})-(\d{2})(?:T(\d{2}):(\d{2}))?$/.exec(value || "");
        if (!match) return null;
        return { y: +match[1], m: +match[2] - 1, d: +match[3], time: match[4] ? match[4] + ":" + match[5] : "" };
    }

    function label(field, value) {
        const parsed = parse(value);
        if (!parsed) return value || field.dataset.emptyLabel;
        return iso(parsed.y, parsed.m, parsed.d) + (parsed.time ? " " + parsed.time : "");
    }

    function refresh(field) {
        const input = field.querySelector("input[type=hidden]");
        const button = field.querySelector(".qs-date-btn");
        button.textContent = label(field, input.value);
        // an empty date does not filter, so it is drawn as "nothing set"
        button.classList.toggle("is-empty", !input.value);
    }

    // a <select> with 00 up to count-1, two digits each
    function numberSelect(count) {
        const select = document.createElement("select");
        for (let i = 0; i < count; i++) {
            const option = document.createElement("option");
            option.value = option.textContent = pad(i);
            select.append(option);
        }
        return select;
    }

    // "YYYY-MM-DDTHH:MM" of a stored value, to compare two of them as text. A day with no time is
    // the start of that day for a From and the end of it for a To.
    function stamp(value, isEnd) {
        const parsed = parse(value);
        if (!parsed) return "";
        return iso(parsed.y, parsed.m, parsed.d) + "T" + (parsed.time || (isEnd ? "23:59" : "00:00"));
    }

    function closePopup() {
        if (popup) popup.remove();
        popup = null;
    }

    function openPopup(field) {
        closePopup();
        const input = field.querySelector("input[type=hidden]");
        const current = parse(input.value);
        const today = new Date();
        let year = current ? current.y : today.getFullYear();
        let month = current ? current.m : today.getMonth();
        let picked = current ? iso(current.y, current.m, current.d) : "";
        let timeOn = Boolean(current && current.time);
        const isEnd = Boolean(field.dataset.end);
        const todayIso = iso(today.getFullYear(), today.getMonth(), today.getDate());
        const nowStamp = todayIso + "T" + pad(today.getHours()) + ":" + pad(today.getMinutes());
        // the other date of the pair: a From can't go past the To, nor a To before the From
        const otherInput = Array.from(field.closest("form").querySelectorAll(".qs-date-field"))
            .filter(function (other) {
                return other !== field;
            })[0]
            .querySelector("input[type=hidden]");
        const otherDay = parse(otherInput.value);
        const otherIso = otherDay ? iso(otherDay.y, otherDay.m, otherDay.d) : "";

        // why the current choice can't be applied, or "" when it can
        function problem() {
            if (!picked) return "";
            if (picked > todayIso) return "Future dates can't be chosen.";
            const value = nextValue();
            if (timeOn && stamp(value, isEnd) > nowStamp) return "That time hasn't happened yet.";
            const from = isEnd ? stamp(otherInput.value, false) : stamp(value, false);
            const to = isEnd ? stamp(value, true) : stamp(otherInput.value, true);
            if (from && to && from > to) return "The start can't be after the end.";
            return "";
        }

        // a day can't be picked when it is in the future or would put the start after the end
        function dayAllowed(dayIso) {
            if (dayIso > todayIso) return false;
            if (otherIso && (isEnd ? dayIso < otherIso : dayIso > otherIso)) return false;
            return true;
        }

        popup = document.createElement("div");
        popup.className = "qs-date-popup";

        const head = document.createElement("div");
        head.className = "qs-date-head";
        const prev = document.createElement("button");
        prev.type = "button";
        prev.textContent = "‹";
        const next = document.createElement("button");
        next.type = "button";
        next.textContent = "›";
        const title = document.createElement("span");
        head.append(prev, title, next);

        const grid = document.createElement("div");
        grid.className = "qs-date-grid";

        const timeRow = document.createElement("div");
        timeRow.className = "qs-date-time";
        const timeToggle = document.createElement("button");
        timeToggle.type = "button";
        timeToggle.className = "qs-date-settime";
        timeToggle.textContent = "Set time";
        // two drop-downs instead of <input type="time">, which shows 12 or 24 hours depending on
        // the browser's language; the filter always speaks 24 hours
        const timeBox = document.createElement("span");
        timeBox.className = "qs-date-timebox";
        const hourSelect = numberSelect(24);
        const minuteSelect = numberSelect(60);
        const colon = document.createElement("span");
        colon.textContent = ":";
        timeBox.append(hourSelect, colon, minuteSelect);
        const startTime = current && current.time ? current.time : field.dataset.end ? "23:59" : "00:00";
        hourSelect.value = startTime.slice(0, 2);
        minuteSelect.value = startTime.slice(3, 5);
        timeRow.append(timeToggle, timeBox);

        const hint = document.createElement("div");
        hint.className = "qs-date-hint";
        const actions = document.createElement("div");
        actions.className = "qs-date-actions";
        const ok = document.createElement("button");
        ok.type = "button";
        ok.textContent = "OK";
        ok.className = "qs-date-ok";
        const clear = document.createElement("button");
        clear.type = "button";
        clear.textContent = "Clear";
        actions.append(ok, clear);

        // what the field would hold if OK were pressed now
        function nextValue() {
            if (!picked) return "";
            return picked + (timeOn ? "T" + hourSelect.value + ":" + minuteSelect.value : "");
        }

        // OK only shows when there is something new to apply, Clear only when there is something to clear
        function drawActions() {
            const why = problem();
            hint.textContent = why;
            hint.hidden = !why;
            ok.hidden = !picked || nextValue() === input.value || Boolean(why);
            clear.hidden = !input.value;
            actions.hidden = ok.hidden && clear.hidden;
        }

        function drawTime() {
            timeBox.hidden = !timeOn;
            timeToggle.textContent = timeOn ? "Remove time" : "Set time";
            drawActions();
        }

        function drawGrid() {
            title.textContent = MONTHS[month] + " " + year;
            grid.textContent = "";
            DAYS.forEach(function (name) {
                const cell = document.createElement("span");
                cell.className = "qs-date-dow";
                cell.textContent = name;
                grid.append(cell);
            });
            next.disabled = year === today.getFullYear() && month === today.getMonth();
            const lead = (new Date(year, month, 1).getDay() + 6) % 7; // weeks start on Monday
            for (let i = 0; i < lead; i++) grid.append(document.createElement("span"));
            const count = new Date(year, month + 1, 0).getDate();
            for (let day = 1; day <= count; day++) {
                const cell = document.createElement("button");
                cell.type = "button";
                cell.textContent = day;
                const value = iso(year, month, day);
                if (!dayAllowed(value)) {
                    cell.disabled = true;
                    cell.classList.add("is-disabled");
                }
                // the days between the two ends of the range get a soft background
                const rangeStart = isEnd ? otherIso : picked;
                const rangeEnd = isEnd ? picked : otherIso;
                if (rangeStart && rangeEnd && value >= rangeStart && value <= rangeEnd) {
                    cell.classList.add("is-in-range");
                }
                if (value === picked) cell.classList.add("is-picked");
                if (value === iso(today.getFullYear(), today.getMonth(), today.getDate())) cell.classList.add("is-today");
                cell.addEventListener("click", function () {
                    picked = value;
                    drawGrid();
                    drawActions();
                });
                grid.append(cell);
            }
        }

        prev.addEventListener("click", function () {
            month -= 1;
            if (month < 0) {
                month = 11;
                year -= 1;
            }
            drawGrid();
        });
        next.addEventListener("click", function () {
            month += 1;
            if (month > 11) {
                month = 0;
                year += 1;
            }
            drawGrid();
        });
        timeToggle.addEventListener("click", function () {
            timeOn = !timeOn;
            drawTime();
        });
        hourSelect.addEventListener("change", drawActions);
        minuteSelect.addEventListener("change", drawActions);
        // OK and Clear only set the date; the Search button next to the dates is what applies them
        ok.addEventListener("click", function () {
            input.value = nextValue();
            refresh(field);
            closePopup();
        });
        clear.addEventListener("click", function () {
            input.value = "";
            refresh(field);
            closePopup();
        });

        // redrawing the calendar removes the clicked button from the page, which would make the
        // click look like one outside the popup
        popup.addEventListener("click", function (evt) {
            evt.stopPropagation();
        });
        popup.append(head, grid, timeRow, hint, actions);
        field.append(popup);
        drawGrid();
        drawTime();
    }

    document.querySelectorAll(".qs-date-field").forEach(function (field) {
        refresh(field);
        field.querySelector(".qs-date-btn").addEventListener("click", function (evt) {
            evt.stopPropagation();
            openPopup(field);
        });
    });

    // a click outside the popup, or Escape, closes it without changing anything
    document.addEventListener("click", function (evt) {
        if (popup && !popup.contains(evt.target)) closePopup();
    });
    document.addEventListener("keydown", function (evt) {
        if (evt.key === "Escape") closePopup();
    });
})();
