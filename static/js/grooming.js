document.addEventListener("DOMContentLoaded", () => {
    const provider = document.getElementById("grooming-provider");
    const service = document.getElementById("grooming-service");
    const day = document.getElementById("grooming-date");
    const slot = document.getElementById("grooming-time");
    const message = document.getElementById("grooming-availability-message");
    if (!provider || !service || !day || !slot || !message) return;

    const refresh = async () => {
        slot.replaceChildren(new Option("Loading available times…", ""));
        slot.disabled = true;
        message.textContent = "";
        if (!provider.value || !service.value || !day.value) {
            slot.replaceChildren(new Option("Choose package, provider and date", ""));
            return;
        }
        try {
            const query = new URLSearchParams({
                provider_id: provider.value,
                service_id: service.value,
                date: day.value,
            });
            const response = await fetch(`/grooming-availability?${query}`, {
                headers: { Accept: "application/json" },
            });
            if (!response.ok) throw new Error("Unable to load availability.");
            const data = await response.json();
            slot.replaceChildren(new Option("Select a time", ""));
            data.slots.forEach((value) => slot.add(new Option(value, value)));
            slot.disabled = data.slots.length === 0;
            message.textContent = data.slots.length
                ? `${data.slots.length} available time slot(s)`
                : "No available times for this provider on that date.";
        } catch (error) {
            slot.replaceChildren(new Option("Availability unavailable", ""));
            message.textContent = error.message;
        }
    };

    provider.addEventListener("change", refresh);
    service.addEventListener("change", refresh);
    day.addEventListener("change", refresh);
});
