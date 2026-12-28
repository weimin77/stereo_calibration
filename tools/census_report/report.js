const menu = [...document.querySelectorAll("nav a")];
const sheets = [...document.querySelectorAll("section")];
function currentSection() {
  let i = sheets.findLastIndex(s => s.getBoundingClientRect().top <= 120);
  if (window.innerHeight + scrollY >= document.body.scrollHeight - 1) i = sheets.length - 1;
  menu.forEach((link, j) => {
    if (j === Math.max(0, i)) link.setAttribute("aria-current", "location");
    else link.removeAttribute("aria-current");
  });
}
window.addEventListener("scroll", currentSection, {passive: true});
currentSection();
document.querySelectorAll("button").forEach(button => {
  const sheet = button.closest("section");
  function select(held) {
    sheet.classList.toggle("static", held);
    button.textContent = held ? "旋转点云" : "静态视角";
    button.setAttribute("aria-pressed", String(held));
  }
  select(matchMedia("(prefers-reduced-motion: reduce)").matches);
  button.onclick = () => select(!sheet.classList.contains("static"));
});
