/**
 * PET HUB — shared site JavaScript.
 * Handles responsive mobile navigation, header elevation, footer year,
 * confirmation dialogs and the vaccination form target pet.
 */

document.addEventListener("DOMContentLoaded", () => {
    const navToggle = document.getElementById("nav-toggle");
    const mainNav = document.getElementById("main-nav");
    const siteHeader = document.getElementById("site-header");
    const currentYearEl = document.getElementById("current-year");

    // Toggle mobile navigation drawer
    if (navToggle && mainNav) {
        navToggle.addEventListener("click", () => {
            const isOpen = mainNav.classList.toggle("open");
            navToggle.setAttribute("aria-expanded", String(isOpen));
        });

        // Close mobile drawer when a navigation link is clicked
        mainNav.querySelectorAll("a").forEach((link) => {
            link.addEventListener("click", () => {
                if (mainNav.classList.contains("open")) {
                    mainNav.classList.remove("open");
                    navToggle.setAttribute("aria-expanded", "false");
                }
            });
        });
    }

    // Add subtle shadow to sticky header on scroll
    if (siteHeader) {
        window.addEventListener("scroll", () => {
            if (window.scrollY > 12) {
                siteHeader.classList.add("scrolled");
            } else {
                siteHeader.classList.remove("scrolled");
            }
        });
    }

    // Keep copyright year up to date
    if (currentYearEl) {
        currentYearEl.textContent = String(new Date().getFullYear());
    }

    document.querySelectorAll(".flash-message").forEach((message) => {
        window.setTimeout(() => message.remove(), 5000);
    });

    // Confirmation dialogs without inline event handlers (blocked by CSP)
    document.querySelectorAll("form[data-confirm]").forEach((form) => {
        form.addEventListener("submit", (event) => {
            if (!window.confirm(form.dataset.confirm || "Are you sure?")) {
                event.preventDefault();
            }
        });
    });

    // Accessible dropdown navigation
    const dropdowns = Array.from(document.querySelectorAll(".nav-dropdown"));
    const closeDropdowns = (except) => {
        dropdowns.forEach((dropdown) => {
            if (dropdown === except) return;
            dropdown.classList.remove("open");
            const button = dropdown.querySelector(".nav-drop-btn");
            if (button) button.setAttribute("aria-expanded", "false");
        });
    };
    dropdowns.forEach((dropdown) => {
        const button = dropdown.querySelector(".nav-drop-btn");
        if (!button) return;
        button.addEventListener("click", (event) => {
            event.preventDefault();
            const willOpen = !dropdown.classList.contains("open");
            closeDropdowns(dropdown);
            dropdown.classList.toggle("open", willOpen);
            button.setAttribute("aria-expanded", String(willOpen));
        });
        dropdown.addEventListener("keydown", (event) => {
            if (event.key === "Escape") {
                dropdown.classList.remove("open");
                button.setAttribute("aria-expanded", "false");
                button.focus();
            }
        });
    });
    document.addEventListener("click", (event) => {
        if (!event.target.closest(".nav-dropdown")) closeDropdowns(null);
    });

    // Send the vaccination form to the selected pet's URL
    const vaccinationForm = document.getElementById("vaccination-form");
    if (vaccinationForm && vaccinationForm.dataset.vaccinationAction) {
        vaccinationForm.addEventListener("submit", () => {
            const petField = vaccinationForm.querySelector('select[name="pet_id"]');
            if (petField && petField.value) {
                vaccinationForm.action = vaccinationForm.dataset.vaccinationAction.replace(
                    "__PET_ID__",
                    encodeURIComponent(petField.value)
                );
            }
        });
    }
});
