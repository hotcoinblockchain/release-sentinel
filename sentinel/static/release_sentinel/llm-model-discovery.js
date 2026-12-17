(() => {
    const template = document.getElementById("llm-model-discovery");
    const model = document.getElementById("id_model");
    if (!template || !model || !model.form) return;

    const form = model.form;
    const baseUrl = form.elements.namedItem("base_url");
    const apiKey = form.elements.namedItem("api_key");
    const proxy = form.elements.namedItem("proxy");
    const timeout = form.elements.namedItem("timeout_seconds");
    const csrf = form.elements.namedItem("csrfmiddlewaretoken");
    if (!baseUrl || !apiKey || !proxy || !csrf) return;

    const picker = template.content.firstElementChild.cloneNode(true);
    const control = picker.querySelector("[data-llm-model-control]");
    if (!control) return;
    const options = picker.querySelector("#llm-model-options");
    const toggle = picker.querySelector("#llm-model-toggle");
    const refresh = picker.querySelector("#llm-model-refresh");
    const status = picker.querySelector("#llm-model-status");
    model.replaceWith(picker);
    control.prepend(model);
    // The Unfold fieldset clips its contents. Keep the list at the page's dropdown layer.
    document.body.append(options);
    model.placeholder = "搜索或输入模型名称";
    model.setAttribute("role", "combobox");
    model.setAttribute("autocomplete", "off");
    model.setAttribute("aria-autocomplete", "list");
    model.setAttribute("aria-controls", options.id);
    model.setAttribute("aria-expanded", "false");

    const fallback = form.elements.namedItem("fallback_model");
    const freeModels = document.createElement("datalist");
    if (fallback) {
        freeModels.id = "llm-free-models";
        fallback.setAttribute("list", freeModels.id);
        fallback.after(freeModels);
    }

    let models = [];
    function updateFreeModels() {
        // Suggestions only. Never change the operator's saved model automatically.
        const suggestions = models.filter(id => /(?:^|[:/])free$/i.test(id) && id !== model.value.trim());
        freeModels.replaceChildren(...suggestions.map(id => new Option(id, id)));
    }
    model.addEventListener("change", updateFreeModels);
    let activeIndex = -1;
    let connectionKey;
    let attempted = false;
    let generation = 0;
    let controller;
    let debounce;
    let positionFrame = null;
    let popupEvents;
    const visualViewport = window.visualViewport;
    const controlObserver = window.ResizeObserver ? new ResizeObserver(schedulePosition) : null;

    function positionOptions() {
        const anchor = control.getBoundingClientRect();
        const viewportTop = visualViewport?.offsetTop ?? 0;
        const viewportLeft = visualViewport?.offsetLeft ?? 0;
        const viewportBottom = viewportTop + (visualViewport?.height ?? document.documentElement.clientHeight);
        const viewportRight = viewportLeft + (visualViewport?.width ?? document.documentElement.clientWidth);
        const left = Math.max(anchor.left, viewportLeft);
        const width = Math.min(anchor.right, viewportRight) - left;
        const gap = 4;
        if (width <= 0 || anchor.bottom <= viewportTop || anchor.top >= viewportBottom) {
            setExpanded(false);
            return;
        }

        options.style.left = `${left}px`;
        options.style.width = `${width}px`;
        const maxHeight = 300;
        const desiredHeight = Math.min(maxHeight, options.scrollHeight + options.offsetHeight - options.clientHeight);
        const availableBelow = viewportBottom - anchor.bottom - 2 * gap;
        const availableAbove = anchor.top - viewportTop - 2 * gap;
        const openAbove = availableBelow < desiredHeight && availableAbove > availableBelow;
        const height = Math.min(maxHeight, openAbove ? availableAbove : availableBelow);
        if (height <= 0) {
            setExpanded(false);
            return;
        }
        options.style.maxHeight = `${height}px`;
        options.style.top = openAbove ? "auto" : `${anchor.bottom + gap}px`;
        options.style.bottom = openAbove ? `${window.innerHeight - anchor.top + gap}px` : "auto";
    }

    function schedulePosition() {
        if (!options.hidden && positionFrame === null) {
            positionFrame = requestAnimationFrame(() => {
                positionFrame = null;
                positionOptions();
            });
        }
    }

    function closeOnOutsideClick(event) {
        if (!picker.contains(event.target) && !options.contains(event.target)) setExpanded(false);
    }

    function closeOnEscape(event) {
        if (event.key === "Escape" && !event.isComposing) {
            event.preventDefault();
            setExpanded(false);
        }
    }

    function trackPopup(expanded) {
        if (expanded) {
            popupEvents = new AbortController();
            const {signal} = popupEvents;
            window.addEventListener("scroll", schedulePosition, {capture: true, passive: true, signal});
            window.addEventListener("resize", schedulePosition, {signal});
            visualViewport?.addEventListener("scroll", schedulePosition, {signal});
            visualViewport?.addEventListener("resize", schedulePosition, {signal});
            document.addEventListener("pointerdown", closeOnOutsideClick, {signal});
            document.addEventListener("keydown", closeOnEscape, {signal});
            controlObserver?.observe(control);
        } else {
            popupEvents.abort();
            controlObserver?.disconnect();
            if (positionFrame !== null) cancelAnimationFrame(positionFrame);
            positionFrame = null;
        }
    }

    function activate(index) {
        const previous = options.children[activeIndex];
        if (previous) previous.classList.remove("bg-base-100", "dark:bg-base-700");
        activeIndex = index;
        const active = options.children[index];
        if (active) {
            active.classList.add("bg-base-100", "dark:bg-base-700");
            model.setAttribute("aria-activedescendant", active.id);
            const top = active.offsetTop;
            const bottom = top + active.offsetHeight;
            if (top < options.scrollTop) options.scrollTop = top;
            if (bottom > options.scrollTop + options.clientHeight) options.scrollTop = bottom - options.clientHeight;
        } else {
            model.removeAttribute("aria-activedescendant");
        }
    }

    function setExpanded(expanded) {
        if (expanded === options.hidden) {
            options.hidden = !expanded;
            trackPopup(expanded);
        }
        model.setAttribute("aria-expanded", String(expanded));
        toggle.setAttribute("aria-expanded", String(expanded));
        if (expanded) positionOptions();
        else activate(-1);
    }

    function showOptions(query = "") {
        const term = query.toLowerCase();
        const items = models.filter(id => id.toLowerCase().includes(term));
        activate(-1);
        options.replaceChildren(...items.map((id, i) => {
            const item = document.createElement("li");
            item.id = `llm-model-option-${i}`;
            item.setAttribute("role", "option");
            item.setAttribute("aria-selected", String(model.value === id));
            item.className = "cursor-pointer truncate px-3 py-2 hover:bg-base-100 dark:hover:bg-base-700";
            item.title = id;
            item.textContent = id;
            return item;
        }));
        options.scrollTop = 0;
        setExpanded(items.length > 0);
    }

    function choose(option) {
        model.value = option.textContent;
        model.focus();
        setExpanded(false);
        model.dispatchEvent(new Event("change", {bubbles: true}));
    }

    model.addEventListener("focus", () => showOptions());
    model.addEventListener("input", () => showOptions(model.value));
    function closeOnFocusLeave(event) {
        if (!picker.contains(event.relatedTarget) && !options.contains(event.relatedTarget)) setExpanded(false);
    }
    picker.addEventListener("focusout", closeOnFocusLeave);
    options.addEventListener("focusout", closeOnFocusLeave);
    model.addEventListener("keydown", event => {
        if (event.isComposing) return;
        if (event.key === "ArrowDown" || event.key === "ArrowUp") {
            if (options.hidden) showOptions();
            if (!options.children.length) return;
            event.preventDefault();
            const delta = event.key === "ArrowDown" ? 1 : -1;
            const index = activeIndex === -1 && delta < 0 ? options.children.length - 1 : activeIndex + delta;
            activate(Math.min(Math.max(index, 0), options.children.length - 1));
        } else if (event.key === "Enter" && activeIndex >= 0) {
            event.preventDefault();
            choose(options.children[activeIndex]);
        }
    });
    options.addEventListener("mousedown", event => {
        if (event.target.closest('[role="option"]')) event.preventDefault();
    });
    options.addEventListener("click", event => {
        const option = event.target.closest('[role="option"]');
        if (option && options.contains(option)) choose(option);
    });
    toggle.addEventListener("click", () => {
        if (options.hidden) {
            model.focus();
            showOptions();
        } else {
            setExpanded(false);
        }
    });

    function readConnection() {
        const fields = new URLSearchParams({base_url: baseUrl.value.trim(), api_key: apiKey.value.trim(), proxy: proxy.value});
        if (timeout && timeout.value !== "") fields.set("timeout_seconds", timeout.value);
        return fields;
    }

    function updateConnection() {
        const fields = readConnection();
        const nextKey = fields.toString();
        if (nextKey !== connectionKey) {
            connectionKey = nextKey;
            attempted = false;
            generation += 1;
            controller?.abort();
            models = [];
            updateFreeModels();
            setExpanded(false);
            status.textContent = "";
        }
        return fields;
    }

    function validBaseUrl(value) {
        if (!/^https?:\/\//i.test(value) || value.includes("?") || value.includes("#")) return false;
        try {
            const url = new URL(value);
            return Boolean(url.hostname && !url.username && !url.password);
        } catch {
            return false;
        }
    }

    async function discover(force = false) {
        clearTimeout(debounce);
        const fields = updateConnection();
        if (!validBaseUrl(fields.get("base_url"))) {
            if (force) status.textContent = "请输入有效的 API Base URL。";
            return;
        }
        if (attempted && !force) return;
        attempted = true;
        const requestGeneration = ++generation;
        controller?.abort();
        controller = new AbortController();
        status.textContent = "正在获取模型……";

        function isCurrent() {
            return requestGeneration === generation && fields.toString() === readConnection().toString();
        }

        try {
            const response = await fetch(template.dataset.url, {
                method: "POST",
                headers: {"Accept": "application/json", "X-CSRFToken": csrf.value},
                body: fields,
                signal: controller.signal,
            });
            const data = await response.json();
            if (!isCurrent()) return;
            if (!response.ok || !data.ok || !Array.isArray(data.models)) {
                const details = typeof data.message === "string" ? ` ${data.message}` : "";
                status.textContent = `获取失败，可重试或手动输入。${details}`;
                return;
            }
            models = data.models.map(item => item.id);
            updateFreeModels();
            status.textContent = models.length ? `已获取 ${models.length} 个模型。` : "未返回可选模型，可手动输入。";
            if (!options.hidden) showOptions(model.value);
        } catch {
            if (isCurrent()) status.textContent = "获取失败，可重试或手动输入。";
        }
    }

    function scheduleDiscovery() {
        updateConnection();
        clearTimeout(debounce);
        debounce = setTimeout(discover, 220);
    }

    for (const field of [baseUrl, apiKey, timeout].filter(Boolean)) {
        field.addEventListener("input", () => {
            clearTimeout(debounce);
            updateConnection();
        });
        field.addEventListener("blur", scheduleDiscovery);
    }
    proxy.addEventListener("change", scheduleDiscovery);
    refresh.addEventListener("click", () => discover(true));
    discover();
})();
