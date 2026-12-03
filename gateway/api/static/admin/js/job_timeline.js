// Behaviour of the Job Timeline admin page.
//
// This file exists because the project's Content Security Policy forbids inline <script> blocks
// and inline style attributes, so nothing here may be generated server side and nothing may set
// a style attribute: visibility is driven by the CSS classes in admin/css/job_timeline.css, and
// the chart geometry travels in data-* attributes on the <svg> element.

// --- runner and compute profile filters (combined with AND) ---
(function () {
    let activeRunner = "__all__";
    let activeProfile = "__all__";

    function applyRowFilters() {
        document.querySelectorAll(".job-row").forEach(function (row) {
            const runnerMatch = activeRunner === "__all__" || row.dataset.runner === activeRunner;
            const profileMatch = activeProfile === "__all__" || row.dataset.profile === activeProfile;
            // runner mismatches make the row disappear entirely; profile mismatches only dim it,
            // so a chosen profile still shows where the rest of the chart was
            row.classList.toggle("qs-hidden", !runnerMatch);
            row.style.opacity = profileMatch ? "1" : "0.08";
        });
    }

    document.querySelectorAll(".filter-btn[data-runner]").forEach(function (btn) {
        btn.addEventListener("click", function () {
            document.querySelectorAll(".filter-btn[data-runner]").forEach(function (other) {
                other.classList.remove("active");
            });
            btn.classList.add("active");
            activeRunner = btn.dataset.runner;
            applyRowFilters();
        });
    });

    document.querySelectorAll(".filter-btn[data-profile]").forEach(function (btn) {
        btn.addEventListener("click", function () {
            document.querySelectorAll(".filter-btn[data-profile]").forEach(function (other) {
                other.classList.remove("active");
            });
            btn.classList.add("active");
            activeProfile = btn.dataset.profile;
            document.querySelectorAll(".conc-path").forEach(function (path) {
                path.classList.toggle("is-visible", path.dataset.profile === activeProfile);
            });
            applyRowFilters();
        });
    });
})();

// --- hover cursor: vertical bar plus the time under the pointer ---
(function () {
    const svg = document.getElementById("timeline-svg");
    const cursor = document.getElementById("hover-cursor");
    const bar = document.getElementById("hover-cursor-bar");
    const labelBg = document.getElementById("hover-cursor-label-bg");
    const label = document.getElementById("hover-cursor-label");
    if (!svg || !cursor || !bar || !labelBg || !label) return;

    const marginLeft = parseFloat(svg.dataset.marginLeft);
    const chartW = parseFloat(svg.dataset.chartW);
    const tMinMs = parseFloat(svg.dataset.tMinMs);
    const spanMs = parseFloat(svg.dataset.spanMs);
    const months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

    function pad(n) {
        return String(n).padStart(2, "0");
    }

    // the server sends the range as "plain" UTC milliseconds, so read it back with getUTC* to
    // show the same hour it computed, whatever time zone the browser is in
    function fmtTime(ms) {
        const d = new Date(ms);
        return (
            pad(d.getUTCDate()) +
            "-" +
            months[d.getUTCMonth()] +
            " " +
            pad(d.getUTCHours()) +
            ":" +
            pad(d.getUTCMinutes()) +
            ":" +
            pad(d.getUTCSeconds())
        );
    }

    svg.addEventListener("mousemove", function (evt) {
        const rect = svg.getBoundingClientRect();
        const scaleX = svg.viewBox.baseVal.width / rect.width;
        const xUser = (evt.clientX - rect.left) * scaleX;
        if (xUser < marginLeft || xUser > marginLeft + chartW) {
            cursor.classList.remove("is-visible");
            return;
        }
        const frac = (xUser - marginLeft) / chartW;
        const text = fmtTime(tMinMs + frac * spanMs);
        bar.setAttribute("x", xUser.toFixed(1));
        label.textContent = text;
        label.setAttribute("x", xUser.toFixed(1));
        const labelWidth = text.length * 6.2 + 10;
        labelBg.setAttribute("x", (xUser - labelWidth / 2).toFixed(1));
        labelBg.setAttribute("width", labelWidth.toFixed(1));
        cursor.classList.add("is-visible");
    });

    svg.addEventListener("mouseleave", function () {
        cursor.classList.remove("is-visible");
    });
})();

// --- click a job row to show its details below the chart, and pin its overlap partners ---
(function () {
    const widget = document.querySelector(".qs-timeline");
    const selectedJob = widget ? widget.dataset.selectedJob : "";

    function rowsById(ids) {
        return ids
            .split(",")
            .filter(Boolean)
            .map(function (id) {
                return document.querySelector('.job-row[data-job-id="' + id + '"]');
            })
            .filter(Boolean);
    }

    document.querySelectorAll(".job-row").forEach(function (row) {
        row.addEventListener("click", function () {
            document.querySelectorAll(".job-row").forEach(function (other) {
                other.classList.remove("is-selected", "is-overlap-selected");
            });
            row.classList.add("is-selected");
            const partners = rowsById(row.dataset.overlaps || "");
            if (partners.length) {
                // the clicked job and everything it overlaps light up the same way, as one group
                row.classList.add("is-overlap-selected");
                partners.forEach(function (partner) {
                    partner.classList.add("is-overlap-selected");
                });
            }

            const jobId = row.dataset.jobId;
            document.querySelectorAll(".qs-job-details").forEach(function (panel) {
                panel.classList.toggle("is-visible", panel.dataset.jobId === jobId);
            });

            // on a job's own timeline (and on the home), clicking another job travels to that
            // job's timeline, keeping the number of neighbours or the window that was open
            if (widget && widget.dataset.around && jobId !== selectedJob) {
                window.location.assign(widget.dataset.navBase + "?around=" + jobId + "&" + widget.dataset.navQuery);
            }
        });
    });

    // opened from a job's own "Timeline" button: start with that job already selected
    if (selectedJob) {
        const selectedRow = document.querySelector('.job-row[data-job-id="' + selectedJob + '"]');
        if (selectedRow) selectedRow.dispatchEvent(new MouseEvent("click"));
    }
})();
