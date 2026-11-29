
/* CityPulse UI controller. This original Flask version uses demo sign-in. */
let allLoadedBusinesses = [];
let currentUser = null;
let selectedRole = "customer";
let toastTimer = null;

const $ = (id) => document.getElementById(id);

function safeText(value) {
    return String(value ?? "").replace(/[&<>"']/g, (char) => ({
        "&": "&amp;", "<": "&lt;", ">": "&gt;",
        '"': "&quot;", "'": "&#39;"
    })[char]);
}

function setPage(pageId) {
    ["landingView", "loginView", "appShell"].forEach((id) => {
        const el = $(id);
        if (el) el.hidden = id !== pageId;
    });
    window.scrollTo({ top: 0, behavior: "auto" });
}

function toast(message) {
    let el = $("cityPulseToast");
    if (!el) {
        el = document.createElement("div");
        el.id = "cityPulseToast";
        el.className = "toast-like";
        el.setAttribute("role", "status");
        document.body.appendChild(el);
    }
    el.textContent = message;
    el.hidden = false;
    window.clearTimeout(toastTimer);
    toastTimer = window.setTimeout(() => { el.hidden = true; }, 3300);
}
window.toast = toast;

function chooseRole(role) {
    selectedRole = role === "merchant" ? "merchant" : "customer";
    const isMerchant = selectedRole === "merchant";
    const customerFields = $("customerRegisterFields");
    if (customerFields) customerFields.hidden = isMerchant;
    if ($("registerCustomerCity")) $("registerCustomerCity").required = !isMerchant;
    const merchantFields = $("merchantRegisterFields");
    if (merchantFields) merchantFields.hidden = !isMerchant;
    ["registerBusinessName", "registerCity", "registerCategory", "registerServices"].forEach((id) => {
        if ($(id)) $(id).required = isMerchant;
    });
    const signupTitle = $("signupModal")?.querySelector(".modal-title");
    if (signupTitle) signupTitle.textContent = isMerchant ? "Create merchant account" : "Create your account";
    document.querySelectorAll(".role-btn").forEach((button) => {
        const active = button.dataset.role === selectedRole;
        button.classList.toggle("active", active);
        button.setAttribute("aria-pressed", String(active));
    });
    window.syncCityPulseRoleField?.();
}

function showLogin() {
    if ($("loginError")) {
        $("loginError").hidden = true;
        $("loginError").textContent = "";
    }
    window.syncCityPulseRoleField?.();
    setPage("loginView");
    window.setTimeout(() => $("loginUsername")?.focus(), 40);
}

function showApp(user) {
    currentUser = user;
    window.cityPulseCurrentUser = user;
    window.cityPulseRole = user.role;
    setPage("appShell");

    const displayName = user.name ||
        (user.role === "merchant" ? "Merchant" : "Customer");

    if ($("userNameLabel")) $("userNameLabel").textContent = displayName;
    if ($("dropdownUserName")) $("dropdownUserName").textContent = displayName;
    if ($("dropdownUserRole")) $("dropdownUserRole").textContent = user.role;
    if ($("userAvatar")) {
        $("userAvatar").textContent = displayName.trim().charAt(0).toUpperCase() || "U";
    }
    if ($("customerGreeting")) {
        $("customerGreeting").textContent = `Hello, ${displayName}.`;
    }
    if (user.role === "customer" && $("customerCityChipLabel")) {
        $("customerCityChipLabel").textContent = $("cityFilter")?.value || window.getCityPulseCustomerCity?.() || "All cities";
    }

    closeUserMenu();
    renderWorkspace(user.role);

    if (user.role === "customer") loadBusinesses();
}

// This function only renders a workspace after the server has confirmed the role.
function renderWorkspace(viewName) {
    const view = viewName === "merchant" ? "merchant" : "customer";
    const customerView = $("viewCustomer");
    const merchantView = $("viewMerchant");

    if (customerView) customerView.hidden = view !== "customer";
    if (merchantView) merchantView.hidden = view !== "merchant";
    window.cityPulseRole = view;

    if (view === "customer" && $("dynamicWaitBadge")) {
        $("dynamicWaitBadge").textContent = "Live queue insights";
    }

    if (view === "merchant" && typeof window.refreshMerchantConsole === "function") {
        window.refreshMerchantConsole();
    }
    if (view === "customer" && typeof window.refreshCustomerBookings === "function") {
        window.refreshCustomerBookings();
    }
}

// Keep the browser workspace and Flask session in sync. The API remains the
// authority for merchant access; a client-side role change alone is not enough.
async function switchView(viewName) {
    const requestedRole = viewName === "merchant" ? "merchant" : "customer";
    if (!currentUser) {
        showLogin();
        return false;
    }
    if (currentUser.role === requestedRole) {
        renderWorkspace(requestedRole);
        return true;
    }

    try {
        const response = await fetch("/api/auth/role", {
            method: "PUT",
            headers: { "Content-Type": "application/json", "Accept": "application/json" },
            body: JSON.stringify({ role: requestedRole })
        });
        const result = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(result.error || "You are not authorized for that workspace.");
        currentUser = result.user;
        window.cityPulseCurrentUser = currentUser;
        if ($("dropdownUserRole")) $("dropdownUserRole").textContent = currentUser.role;
        renderWorkspace(currentUser.role);
        if (currentUser.role === "customer") loadBusinesses();
        return true;
    } catch (error) {
        toast(error.message || "You are not authorized for that workspace.");
        renderWorkspace(currentUser.role);
        return false;
    }
}
window.switchView = switchView;

function closeUserMenu() {
    const menu = $("userMenuDropdown");
    const button = $("userMenuBtn");
    if (menu) menu.hidden = true;
    if (button) button.setAttribute("aria-expanded", "false");
}

async function logout() {
    try {
        await fetch("/api/auth/logout", { method: "POST", headers: { "Accept": "application/json" } });
    } catch (error) {
        console.warn("Server sign-out request did not complete.", error);
    }
    currentUser = null;
    window.cityPulseCurrentUser = null;
    window.resetMerchantBusinessContext?.();
    window.cityPulseRole = null;
    closeUserMenu();
    if ($("dynamicWaitBadge")) $("dynamicWaitBadge").textContent = "Live queue insights";
    if ($("loginForm")) $("loginForm").reset();
    if ($("searchInput")) $("searchInput").value = "";
    if ($("categoryFilter")) $("categoryFilter").value = "";
    chooseRole("customer");
    window.restoreCityPulseCustomerCity?.();
    setPage("landingView");
    toast("You have signed out.");
}

async function postJSON(url, payload) {
    const response = await fetch(url, {
        method: "POST",
        headers: { "Content-Type": "application/json", "Accept": "application/json" },
        body: JSON.stringify(payload)
    });
    const result = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(result.error || `Request failed (${response.status}).`);
    return result;
}

function showLoginError(message) {
    const error = $("loginError");
    if (!error) return;
    error.textContent = message;
    error.hidden = false;
}

async function loginAsDemo() {
    const displayName = ($("loginUsername")?.value || "").trim();
    try {
        const result = await postJSON("/api/auth/guest", {
            role: selectedRole,
            name: displayName,
            remember: Boolean($("rememberMe")?.checked)
        });
        showApp(result.user);
        toast(`Demo ${selectedRole} session started.`);
    } catch (error) {
        showLoginError(error.message);
    }
}

async function handleGoogleCredential(response) {
    if (!response || !response.credential) {
        showLoginError("Google did not return a sign-in credential. Please try again.");
        return;
    }
    try {
        const result = await postJSON("/api/auth/google", {
            credential: response.credential,
            remember: Boolean($("rememberMe")?.checked)
        });
        let user = result.user;
        if (selectedRole === "merchant") {
            const roleResponse = await fetch("/api/auth/role", {
                method: "PUT",
                headers: { "Content-Type": "application/json", "Accept": "application/json" },
                body: JSON.stringify({ role: "merchant" })
            });
            const roleResult = await roleResponse.json().catch(() => ({}));
            if (!roleResponse.ok) {
                await fetch("/api/auth/logout", { method: "POST" });
                throw new Error(roleResult.error || "This Google account is not authorized for the merchant workspace.");
            }
            user = roleResult.user;
        }
        showApp(user);
        toast(`Welcome, ${user.name}.`);
    } catch (error) {
        showLoginError(error.message);
    }
}
window.handleGoogleCredential = handleGoogleCredential;

function initializeGoogleSignIn() {
    const host = $("googleSignInBtn");
    const clientId = window.CITYPULSE_GOOGLE_CLIENT_ID || "";
    if (!host) return;
    if (!clientId) {
        host.innerHTML = '<button type="button" class="google-btn google-disabled" disabled><span class="google-g">G</span> Google sign-in needs setup</button>';
        return;
    }
    if (!window.google?.accounts?.id || host.dataset.initialized === "true") return;
    host.dataset.initialized = "true";
    window.google.accounts.id.initialize({
        client_id: clientId,
        callback: handleGoogleCredential,
        auto_select: false
    });
    const buttonWidth = Math.min(340, Math.max(240, (document.documentElement.clientWidth || 380) - 80));
    window.google.accounts.id.renderButton(host, {
        type: "standard", theme: "outline", size: "large",
        text: "continue_with", shape: "rectangular", width: buttonWidth
    });
}
window.initializeGoogleSignIn = initializeGoogleSignIn;

function titleCaseName(value) {
    const trimmed = String(value || "").trim();
    if (!trimmed.includes("@")) return trimmed;

    const localPart = trimmed.split("@")[0]
        .replace(/[._+-]+/g, " ")
        .trim();

    return localPart.replace(/\b\p{L}/gu, (letter) =>
        letter.toUpperCase()
    ) || "Customer";
}

function waitWindow(queueCount) {
    const wait = Math.max(0, Number(queueCount) || 0) * 15;
    return wait === 0 ? "0–5 min" :
        `${Math.max(5, wait - 5)}–${wait + 10} min`;
}

function renderCustomerCards(businesses) {
    const container = $("businessCardsGrid");
    if (!container) return;

    container.innerHTML = "";
    const countLabel = $("businessCount");

    if (countLabel) countLabel.textContent = `${(businesses || []).length} services`;

    if (!businesses || businesses.length === 0) {
        container.innerHTML =
            '<div class="col-12"><div class="empty-state">No businesses match those filters yet. Try another city or category.</div></div>';
        return;
    }

    businesses.forEach((business) => {
        const status = String(business.status || "open").toLowerCase();
        const badgeClass = status === "busy"
            ? "badge-status-busy"
            : (status === "closed"
                ? "badge-status-closed"
                : "badge-status-open");

        const count = Number(business.current_queue) || 0;
        const isClosed = status === "closed";
        const hasServices = Array.isArray(business.services) && business.services.length > 0;
        const buttonDisabled = isClosed || !hasServices;
        const buttonLabel = isClosed
            ? "Currently Closed"
            : (!hasServices ? "No Services Listed" : 'Book Now <span aria-hidden="true">→</span>');
        const col = document.createElement("div");
        col.className = "col-sm-6 col-lg-4";

        col.innerHTML = `
          <article class="cp-card d-flex flex-column">
            <div class="d-flex justify-content-between align-items-start gap-2 mb-2">
              <h5 class="fw-bold mb-0">${safeText(business.name || "Local business")}</h5>
              <span class="badge ${badgeClass} rounded-pill text-uppercase px-2 py-2">${safeText(status)}</span>
            </div>
            <p class="business-card-meta mb-3">${safeText(business.category || "Local service")} <span aria-hidden="true">·</span> ${safeText(business.city || "Nearby")}</p>
            <div class="business-stat-row"><span>Current line</span><strong>${count} ${count === 1 ? "person" : "people"}</strong></div>
            <div class="business-stat-row mb-4"><span>Estimated wait</span><strong>${safeText(business.wait_stats?.display || waitWindow(count))}</strong></div>
            <button type="button" class="btn btn-cp-outline w-100 mt-auto book-business-btn" data-business-id="${Number(business.id) || 0}" ${buttonDisabled ? "disabled" : ""}>${buttonLabel}</button>
          </article>`;

        container.appendChild(col);

        const bookButton = col.querySelector(".book-business-btn");
        if (!buttonDisabled) {
            bookButton.addEventListener("click", () => {
                openCustomerBookingModal(
                    Number(business.id) || 0,
                    business.name || "Local business",
                    business.services || []
                );
            });
        }
    });
}

function syncCityFilterOptions(businesses) {
    const filter = $("cityFilter");
    if (!filter || !Array.isArray(businesses)) return;
    const currentValue = filter.value;
    businesses.forEach((business) => {
        const city = String(business?.city || "").trim().replace(/\s+/g, " ");
        if (!city) return;
        const exists = Array.from(filter.options).some(
            (opt) => opt.value.toLowerCase() === city.toLowerCase()
        );
        if (!exists) {
            const option = document.createElement("option");
            option.value = city;
            option.textContent = city;
            filter.appendChild(option);
        }
    });
    if (currentValue) filter.value = currentValue;
}

async function loadBusinesses() {
    const container = $("businessCardsGrid");

    if (container && !allLoadedBusinesses.length) {
        container.innerHTML =
            '<div class="col-12"><div class="empty-state">Loading local services…</div></div>';
    }

    try {
        const response = await fetch("/api/businesses", {
            headers: { "Accept": "application/json" }
        });

        if (!response.ok) {
            throw new Error(`Business list returned ${response.status}`);
        }

        allLoadedBusinesses = await response.json();
        syncCityFilterOptions(allLoadedBusinesses);
        handleFilterChange();
    } catch (error) {
        console.error("Could not load CityPulse businesses:", error);
        if (container) {
            container.innerHTML =
                '<div class="col-12"><div class="empty-state">Could not load services. Check that the Flask server is running and the database is initialized.</div></div>';
        }
    }
}

function handleFilterChange() {
    const query = ($("searchInput")?.value || "").trim().toLowerCase();
    const city = ($("cityFilter")?.value || "").trim().toLowerCase();
    const category = $("categoryFilter")?.value || "";

    const filtered = allLoadedBusinesses.filter((business) => {
        const name = String(business.name || "").toLowerCase();
        const businessCity = String(business.city || "").trim().toLowerCase();
        const businessCategory = String(business.category || "");

        return name.includes(query) &&
            (!city || businessCity === city) &&
            (!category || businessCategory === category ||
                businessCategory.toLowerCase().includes(category.toLowerCase()));
    });

    renderCustomerCards(filtered);
}

function openCustomerBookingModal(businessId, businessName, services = []) {
    if (!(window.bootstrap && bootstrap.Modal)) {
        toast("Booking dialog could not open. Please reload the page.");
        return;
    }

    $("modalBusinessId").value = String(businessId);
    $("customerBookingModalTitle").textContent = `Book at ${businessName}`;
    $("onlineCustomerName").value = currentUser?.name || "";
    const serviceSelect = $("onlineServiceSelect");
    const submitBtn = $("onlineBookingForm")?.querySelector('button[type="submit"]');
    if (serviceSelect) {
        if (Array.isArray(services) && services.length) {
            serviceSelect.innerHTML = services.map(service => `<option value="${Number(service.id)}">${safeText(service.name)} (~${Number(service.current_estimated_duration) || 15}m)</option>`).join("");
            serviceSelect.disabled = false;
            if (submitBtn) submitBtn.disabled = false;
        } else {
            serviceSelect.innerHTML = '<option value="">No services available</option>';
            serviceSelect.disabled = true;
            if (submitBtn) submitBtn.disabled = true;
        }
    }

    const modalEl = $("customerBookingModal");
    bootstrap.Modal.getOrCreateInstance(modalEl).show();
}
window.openCustomerBookingModal = openCustomerBookingModal;

async function handleLoginSubmit(event) {
    event.preventDefault();
    if ($("loginError")) { $("loginError").hidden = true; $("loginError").textContent = ""; }
    const email = ($("loginUsername")?.value || "").trim();
    const password = $("loginPassword")?.value || "";
    if (!email || !password) {
        showLoginError("Enter the email and password for your CityPulse account. For a demo session, use Continue as demo.");
        return;
    }
    try {
        const result = await postJSON("/api/auth/login", {
            email, password, role: selectedRole,
            remember: Boolean($("rememberMe")?.checked)
        });
        showApp(result.user);
        toast(`Welcome back, ${result.user.name}.`);
    } catch (error) {
        showLoginError(error.message);
    }
}

async function handleRegisterSubmit(event) {
    event.preventDefault();
    const name = ($("registerName")?.value || "").trim();
    const email = ($("registerEmail")?.value || "").trim();
    const password = $("registerPassword")?.value || "";
    const confirm = $("registerPasswordConfirm")?.value || "";
    const error = $("registerError");
    if (error) {
        error.hidden = true;
        error.textContent = "";
    }
    if (password !== confirm) {
        error.textContent = "The passwords do not match."; error.hidden = false; return;
    }
    const customerCity = ($("registerCustomerCity")?.value || "").trim().replace(/\s+/g, " ");
    if (selectedRole === "customer" && !customerCity) {
        error.textContent = "Please enter your city to continue.";
        error.hidden = false;
        $("registerCustomerCity")?.focus();
        return;
    }
    try {
        const payload = {
            name, email, password,
            remember: Boolean($("rememberMe")?.checked), role: selectedRole
        };
        if (selectedRole === "merchant") {
            payload.business_name = ($("registerBusinessName")?.value || "").trim();
            payload.city = ($("registerCity")?.value || "").trim();
            payload.category = $("registerCategory")?.value || "";
            payload.services = ($("registerServices")?.value || "").split(",").map(value => value.trim()).filter(Boolean);
        }
        const result = await postJSON("/api/auth/register", payload);
        if (selectedRole === "customer" && customerCity) {
            if ($("customerCityInput")) $("customerCityInput").value = customerCity;
            window.applyCityPulseCustomerCity?.(customerCity, false);
        }
        bootstrap.Modal.getOrCreateInstance($("signupModal")).hide();
        $("registerForm").reset();
        showApp(result.user);
        toast(selectedRole === "merchant" ? "Your merchant account and business profile are ready." : "Your CityPulse account has been created.");
    } catch (err) {
        error.textContent = err.message; error.hidden = false;
    }
}

async function handleForgotPasswordSubmit(event) {
    event.preventDefault();
    const error = $("forgotPasswordError");
    const email = ($("forgotPasswordEmail")?.value || "").trim();
    if (error) {
        error.hidden = true;
        error.textContent = "";
    }
    const submit = event.submitter;
    if (submit) submit.disabled = true;
    try {
        const result = await postJSON("/api/auth/forgot-password", { email });
        const forgotEl = $("forgotPasswordModal");
        const instance = forgotEl ? bootstrap.Modal.getInstance(forgotEl) : null;
        const openResetStep = () => {
            if ($("resetEmailInput")) $("resetEmailInput").value = email;
            if ($("resetVerificationCode")) $("resetVerificationCode").value = "";
            if ($("resetNewPassword")) $("resetNewPassword").value = "";
            if ($("resetConfirmPassword")) $("resetConfirmPassword").value = "";
            if ($("resetPasswordError")) {
                $("resetPasswordError").hidden = true;
                $("resetPasswordError").textContent = "";
            }
            bootstrap.Modal.getOrCreateInstance($("resetPasswordModal")).show();
            window.setTimeout(() => $("resetVerificationCode")?.focus(), 120);
        };
        if (instance) {
            forgotEl.addEventListener("hidden.bs.modal", openResetStep, { once: true });
            instance.hide();
        } else {
            openResetStep();
        }
        $("forgotPasswordForm").reset();
        toast(result.message || "If an account exists, a verification code has been sent.");
    } catch (err) {
        if (error) {
            error.textContent = err.message;
            error.hidden = false;
        }
    } finally {
        if (submit) submit.disabled = false;
    }
}

async function handleResetPasswordSubmit(event) {
    event.preventDefault();
    const email = ($("resetEmailInput")?.value || "").trim();
    const code = ($("resetVerificationCode")?.value || "").trim();
    const password = $("resetNewPassword")?.value || "";
    const confirm = $("resetConfirmPassword")?.value || "";
    const error = $("resetPasswordError");
    if (error) {
        error.hidden = true;
        error.textContent = "";
    }
    if (!/^\d{6}$/.test(code)) {
        if (error) {
            error.textContent = "Enter the 6-digit verification code sent to your email.";
            error.hidden = false;
        }
        $("resetVerificationCode")?.focus();
        return;
    }
    if (password !== confirm) {
        if (error) {
            error.textContent = "The passwords do not match.";
            error.hidden = false;
        }
        return;
    }
    const submit = event.submitter;
    if (submit) submit.disabled = true;
    try {
        const result = await postJSON("/api/auth/reset-password", { email, code, password });
        bootstrap.Modal.getOrCreateInstance($("resetPasswordModal")).hide();
        $("resetPasswordForm").reset();
        if ($("loginUsername") && email) $("loginUsername").value = email;
        showLogin();
        toast(result.message || "Password reset. Please sign in.");
    } catch (err) {
        if (error) {
            error.textContent = err.message;
            error.hidden = false;
        }
    } finally {
        if (submit) submit.disabled = false;
    }
}

async function submitBooking(event) {
    event.preventDefault();

    const name = ($("onlineCustomerName").value || "").trim();
    if (!name) {
        toast("Please enter a name for this booking.");
        return;
    }

    const businessId = Number($("modalBusinessId").value);
    const serviceId = Number($("onlineServiceSelect").value);
    if (!businessId || !serviceId) {
        toast("Please select an available service.");
        return;
    }

    const submit = event.submitter;
    if (submit) submit.disabled = true;

    const payload = {
        business_id: businessId,
        service_id: serviceId,
        customer_name: name,
        notes: ($("onlineCustomerNotes").value || "").trim()
    };

    try {
        const response = await fetch("/api/appointments", {
            method: "POST",
            headers: {
                "Content-Type": "application/json",
                "Accept": "application/json"
            },
            body: JSON.stringify(payload)
        });

        const result = await response.json().catch(() => ({}));
        if (!response.ok) {
            throw new Error(result.error || "Booking could not be created.");
        }

        const modal = bootstrap.Modal.getInstance($("customerBookingModal"));
        if (modal) modal.hide();

        $("onlineBookingForm").reset();
        toast(result.message || "Your booking was created.");
        if (typeof window.refreshCustomerBookings === "function") await window.refreshCustomerBookings();
        await loadBusinesses();
    } catch (error) {
        toast(error.message || "Booking failed. Please try again.");
    } finally {
        if (submit) submit.disabled = false;
    }
}

function closeHomeLinks() {
    setPage("landingView");
    $("top")?.scrollIntoView({ behavior: "smooth" });
}

async function openProfileModal() {
    closeUserMenu();
    if (!currentUser) {
        showLogin();
        return;
    }
    if (!(window.bootstrap && bootstrap.Modal)) {
        toast("Profile dialog could not open. Please reload the page.");
        return;
    }
    if ($("profileNameValue")) $("profileNameValue").textContent = currentUser.name || "CityPulse User";
    if ($("profileEmailValue")) $("profileEmailValue").textContent = currentUser.email || "Demo session (no email)";
    if ($("profileRoleValue")) $("profileRoleValue").textContent = currentUser.role || "customer";
    if ($("profileProviderValue")) $("profileProviderValue").textContent = currentUser.provider || "local";

    const isMerchant = currentUser.role === "merchant";
    if ($("profileCityRow")) $("profileCityRow").hidden = isMerchant;
    if ($("profileBusinessSection")) $("profileBusinessSection").hidden = !isMerchant;

    if (!isMerchant) {
        const activeCity = $("cityFilter")?.value || window.getCityPulseCustomerCity?.() || "All cities";
        if ($("profileCityValue")) $("profileCityValue").textContent = activeCity;
    } else {
        if ($("profileBusinessName")) $("profileBusinessName").textContent = "Loading…";
        if ($("profileBusinessCity")) $("profileBusinessCity").textContent = "—";
        if ($("profileBusinessCategory")) $("profileBusinessCategory").textContent = "—";
        if ($("profileBusinessStatus")) $("profileBusinessStatus").textContent = "—";
        try {
            const response = await fetch("/api/my-business", { headers: { "Accept": "application/json" } });
            const data = await response.json().catch(() => ({}));
            if (response.ok && data.business) {
                if ($("profileBusinessName")) $("profileBusinessName").textContent = data.business.name || "—";
                if ($("profileBusinessCity")) $("profileBusinessCity").textContent = data.business.city || "—";
                if ($("profileBusinessCategory")) $("profileBusinessCategory").textContent = data.business.category || "—";
                if ($("profileBusinessStatus")) $("profileBusinessStatus").textContent = data.business.status || "open";
            } else {
                if ($("profileBusinessName")) $("profileBusinessName").textContent = "Not set up yet";
            }
        } catch (_) {
            if ($("profileBusinessName")) $("profileBusinessName").textContent = "Unavailable";
        }
    }

    bootstrap.Modal.getOrCreateInstance($("profileModal")).show();
}

async function openSettingsModal() {
    closeUserMenu();
    if (!currentUser) {
        showLogin();
        return;
    }
    if (!(window.bootstrap && bootstrap.Modal)) {
        toast("Settings dialog could not open. Please reload the page.");
        return;
    }
    const errorEl = $("settingsError");
    if (errorEl) {
        errorEl.hidden = true;
        errorEl.textContent = "";
    }

    const isMerchant = currentUser.role === "merchant";
    if ($("customerSettingsSection")) $("customerSettingsSection").hidden = isMerchant;
    if ($("merchantSettingsSection")) $("merchantSettingsSection").hidden = !isMerchant;

    if (!isMerchant) {
        if ($("settingsSaveBtn")) $("settingsSaveBtn").disabled = false;
        const currentCity = $("cityFilter")?.value || window.getCityPulseCustomerCity?.() || "";
        if ($("settingsCustomerCity")) $("settingsCustomerCity").value = currentCity;
    } else {
        const modal = $("settingsModal");
        const statusSelect = $("settingsBusinessStatus");
        const saveBtn = $("settingsSaveBtn");
        const note = $("settingsMerchantNote");
        if (modal) modal.dataset.businessId = "";
        if (statusSelect) statusSelect.disabled = true;
        if (saveBtn) saveBtn.disabled = true;
        if (note) note.hidden = true;

        try {
            const response = await fetch("/api/my-business", { headers: { "Accept": "application/json" } });
            const data = await response.json().catch(() => ({}));
            if (response.ok && data.business) {
                if (modal) modal.dataset.businessId = String(data.business.id);
                if (statusSelect) {
                    statusSelect.value = data.business.status || "open";
                    statusSelect.disabled = false;
                }
                if (saveBtn) saveBtn.disabled = false;
            } else if (note) {
                note.hidden = false;
            }
        } catch (_) {
            if (errorEl) {
                errorEl.textContent = "Could not load business settings.";
                errorEl.hidden = false;
            }
        }
    }

    bootstrap.Modal.getOrCreateInstance($("settingsModal")).show();
}

async function handleSettingsSubmit(event) {
    event.preventDefault();
    if (!currentUser) return;
    const errorEl = $("settingsError");
    if (errorEl) {
        errorEl.hidden = true;
        errorEl.textContent = "";
    }

    if (currentUser.role !== "merchant") {
        const city = ($("settingsCustomerCity")?.value || "").trim().replace(/\s+/g, " ");
        if (!city) {
            if (errorEl) {
                errorEl.textContent = "Please enter a city name, or click Show all cities instead.";
                errorEl.hidden = false;
            }
            $("settingsCustomerCity")?.focus();
            return;
        }
        if ($("customerCityInput")) $("customerCityInput").value = city;
        window.applyCityPulseCustomerCity?.(city, true);
        bootstrap.Modal.getInstance($("settingsModal"))?.hide();
        toast(`City updated to ${city}.`);
        return;
    }

    const businessId = Number($("settingsModal")?.dataset.businessId || 0);
    const status = $("settingsBusinessStatus")?.value || "open";
    if (!businessId) {
        if (errorEl) {
            errorEl.textContent = "Set up your business profile first.";
            errorEl.hidden = false;
        }
        return;
    }

    const saveBtn = $("settingsSaveBtn");
    if (saveBtn) saveBtn.disabled = true;
    try {
        const response = await fetch(`/api/businesses/${businessId}/status`, {
            method: "PUT",
            headers: { "Content-Type": "application/json", "Accept": "application/json" },
            body: JSON.stringify({ status })
        });
        const result = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(result.error || "Could not update business status.");
        bootstrap.Modal.getInstance($("settingsModal"))?.hide();
        toast(result.message || `Business status updated to ${status}.`);
        if (typeof window.refreshMerchantConsole === "function") {
            await window.refreshMerchantConsole();
        }
    } catch (error) {
        if (errorEl) {
            errorEl.textContent = error.message;
            errorEl.hidden = false;
        }
    } finally {
        if (saveBtn) saveBtn.disabled = false;
    }
}

document.addEventListener("DOMContentLoaded", () => {
    // Landing-to-login navigation.
    ["navGetStarted", "heroGetStarted", "bottomGetStarted"].forEach((id) =>
        $(id)?.addEventListener("click", showLogin)
    );

    document.querySelectorAll(".landing-links a").forEach((link) => {
        link.addEventListener("click", () => {
            document.querySelectorAll(".landing-links a").forEach((item) => item.classList.remove("active"));
            link.classList.add("active");
        });
    });

    const activatePreviewControl = (el) => {
        const category = el.dataset.previewCategory;
        const action = el.dataset.previewAction;
        if (category) {
            if ($("categoryFilter")) $("categoryFilter").value = category;
            showLogin();
            return;
        }
        if (action === "features") {
            $("features")?.scrollIntoView({ behavior: "smooth" });
            return;
        }
        showLogin();
    };

    document.querySelectorAll("[data-preview-category], [data-preview-action]").forEach((el) => {
        el.addEventListener("click", () => activatePreviewControl(el));
        el.addEventListener("keydown", (event) => {
            if (event.key === "Enter" || event.key === " ") {
                event.preventDefault();
                activatePreviewControl(el);
            }
        });
    });

    $("backToHomeBtn")?.addEventListener("click", closeHomeLinks);
    $("brandHomeLink")?.addEventListener("click", (event) => {
        event.preventDefault();
        closeHomeLinks();
    });
    $("loginBrandLink")?.addEventListener("click", (event) => {
        event.preventDefault();
        closeHomeLinks();
    });
    $("appBrandLink")?.addEventListener("click", (event) => {
        event.preventDefault();
        closeUserMenu();
        window.scrollTo({ top: 0, behavior: "smooth" });
        if (currentUser?.role === "merchant") {
            window.refreshMerchantConsole?.();
        } else if (currentUser) {
            loadBusinesses();
            window.refreshCustomerBookings?.();
        }
    });

    document.querySelectorAll(".role-btn").forEach((button) => {
        button.addEventListener("click", () => chooseRole(button.dataset.role));
    });

    $("loginForm")?.addEventListener("submit", handleLoginSubmit);
    $("demoSignInBtn")?.addEventListener("click", loginAsDemo);
    $("registerForm")?.addEventListener("submit", handleRegisterSubmit);
    $("refreshCustomerBookingsBtn")?.addEventListener("click", () => window.refreshCustomerBookings?.());
    $("forgotPasswordForm")?.addEventListener("submit", handleForgotPasswordSubmit);
    $("resetPasswordForm")?.addEventListener("submit", handleResetPasswordSubmit);
    $("resendResetCodeBtn")?.addEventListener("click", async () => {
        const email = ($("resetEmailInput")?.value || "").trim();
        const error = $("resetPasswordError");
        if (error) {
            error.hidden = true;
            error.textContent = "";
        }
        if (!email) {
            if (error) {
                error.textContent = "Enter your email address first.";
                error.hidden = false;
            }
            return;
        }
        const btn = $("resendResetCodeBtn");
        if (btn) btn.disabled = true;
        try {
            const result = await postJSON("/api/auth/forgot-password", { email });
            toast(result.message || "A new verification code has been sent.");
        } catch (err) {
            if (error) {
                error.textContent = err.message;
                error.hidden = false;
            }
        } finally {
            if (btn) btn.disabled = false;
        }
    });

    $("forgotPasswordBtn")?.addEventListener("click", () => {
        if ($("forgotPasswordError")) {
            $("forgotPasswordError").hidden = true;
            $("forgotPasswordError").textContent = "";
        }
        if ($("loginUsername")?.value.includes("@")) $("forgotPasswordEmail").value = $("loginUsername").value.trim();
        bootstrap.Modal.getOrCreateInstance($("forgotPasswordModal")).show();
    });

    $("signUpBtn")?.addEventListener("click", () => {
        chooseRole(selectedRole);
        const cityField = $("registerCustomerCity");
        if (cityField && !cityField.value.trim()) {
            const existingCity = window.getCityPulseCustomerCity?.() || "";
            if (existingCity) cityField.value = existingCity;
        }
        $("registerError").hidden = true;
        bootstrap.Modal.getOrCreateInstance($("signupModal")).show();
    });

    $("togglePasswordBtn")?.addEventListener("click", () => {
        const field = $("loginPassword");
        const showing = field.type === "text";
        field.type = showing ? "password" : "text";
        $("togglePasswordBtn").setAttribute(
            "aria-label",
            showing ? "Show password" : "Hide password"
        );
    });

    $("userMenuBtn")?.addEventListener("click", (event) => {
        event.stopPropagation();
        const menu = $("userMenuDropdown");
        const open = menu.hidden;
        menu.hidden = !open;
        $("userMenuBtn").setAttribute("aria-expanded", String(open));
    });

    document.addEventListener("click", (event) => {
        if (!event.target.closest(".user-menu-wrap")) closeUserMenu();
    });

    document.addEventListener("keydown", (event) => {
        if (event.key === "Escape") closeUserMenu();
    });

    $("logoutBtn")?.addEventListener("click", logout);

    $("profileMenuBtn")?.addEventListener("click", openProfileModal);

    $("settingsMenuBtn")?.addEventListener("click", openSettingsModal);

    $("profileToSettingsBtn")?.addEventListener("click", () => {
        const profileEl = $("profileModal");
        const instance = profileEl ? bootstrap.Modal.getInstance(profileEl) : null;
        if (instance) {
            profileEl.addEventListener("hidden.bs.modal", openSettingsModal, { once: true });
            instance.hide();
        } else {
            openSettingsModal();
        }
    });

    $("settingsForm")?.addEventListener("submit", handleSettingsSubmit);

    $("settingsAllCitiesBtn")?.addEventListener("click", () => {
        if ($("cityFilter")) $("cityFilter").value = "";
        if ($("customerCityChipLabel")) $("customerCityChipLabel").textContent = "All cities";
        handleFilterChange();
        bootstrap.Modal.getInstance($("settingsModal"))?.hide();
        toast("Showing businesses in all cities.");
    });

    $("searchInput")?.addEventListener("input", handleFilterChange);
    $("cityFilter")?.addEventListener("change", () => {
        const selectedCity = $("cityFilter")?.value || "";
        if (selectedCity) {
            if ($("customerCityInput")) $("customerCityInput").value = selectedCity;
            window.applyCityPulseCustomerCity?.(selectedCity, false);
        } else if ($("customerCityChipLabel")) {
            $("customerCityChipLabel").textContent = "All cities";
        }
        handleFilterChange();
    });
    $("categoryFilter")?.addEventListener("change", handleFilterChange);
    $("onlineBookingForm")?.addEventListener("submit", submitBooking);

    // Optional name / #n walk-in control.
    const walkInName = $("walkInCustomerName");
    const numberBtn = $("walkInNumberBtn");

    numberBtn?.addEventListener("click", () => {
        const checkbox = $("walkInUseNumber");
        checkbox.checked = !checkbox.checked;
        numberBtn.setAttribute("aria-pressed", String(checkbox.checked));
        numberBtn.textContent = checkbox.checked ? "Using #n ✓" : "Use #n";

        if (checkbox.checked && walkInName) {
            walkInName.value = "";
            walkInName.disabled = true;
        } else if (walkInName) {
            walkInName.disabled = false;
            walkInName.focus();
        }
    });

    walkInName?.addEventListener("input", () => {
        if ($("walkInUseNumber")?.checked) {
            $("walkInUseNumber").checked = false;
            numberBtn?.setAttribute("aria-pressed", "false");
            if (numberBtn) numberBtn.textContent = "Use #n";
        }
    });

    // Hide demo controls when disabled by server configuration.
    if (window.CITYPULSE_DEMO_LOGIN_ENABLED === false) {
        if ($("demoSignInBtn")) $("demoSignInBtn").hidden = true;
        if ($("demoSignInNote")) $("demoSignInNote").hidden = true;
    }

    // Render the real Google Identity button only when an OAuth client ID is configured.
    window.addEventListener("load", initializeGoogleSignIn, { once: true });
    if (document.readyState === "complete") initializeGoogleSignIn();

    // Register service worker for PWA / Android Trusted Web Activity support.
    if ("serviceWorker" in navigator) {
        navigator.serviceWorker.register("/sw.js").catch(() => {});
    }

    // Restore the server session (not a client-only role) after reload.
    fetch("/api/me", { headers: { "Accept": "application/json" } })
        .then((response) => response.json())
        .then((state) => {
            if (state.authenticated && state.user) showApp(state.user);
            else setPage("landingView");
        })
        .catch(() => setPage("landingView"));
});
