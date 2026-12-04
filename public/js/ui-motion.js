(() => {
  const reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)");

  if (reduceMotion.matches) {
    return;
  }

  const buttons = document.querySelectorAll(
    "button.btn, a.btn, .btn-category-dropdown, .btn-login-header, .location-btn"
  );

  buttons.forEach((button) => {
    button.classList.add("ui-motion-button");
  });

  if (!("IntersectionObserver" in window)) {
    return;
  }

  const cards = document.querySelectorAll(".card, [class*='-card']");
  cards.forEach((card, index) => {
    card.classList.add("ui-motion-card", "ui-motion-reveal");
    card.style.setProperty("--ui-motion-delay", `${Math.min(index, 5) * 65}ms`);
  });

  const observer = new IntersectionObserver(
    (entries, currentObserver) => {
      entries.forEach((entry) => {
        if (entry.isIntersecting) {
          entry.target.classList.add("is-visible");
          currentObserver.unobserve(entry.target);
        }
      });
    },
    { threshold: 0.12, rootMargin: "0px 0px -32px 0px" }
  );

  cards.forEach((card) => observer.observe(card));
})();
