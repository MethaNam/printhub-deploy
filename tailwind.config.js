/** Tailwind build config — รันจาก repo root:
 *   npx tailwindcss -c tailwind.config.js -i assets/input.css -o assets/app.css --minify
 */
/** @type {import('tailwindcss').Config} */
module.exports = {
  content: ["./index.html"],
  theme: {
    extend: {
      fontFamily: {
        sans: ['"IBM Plex Sans Thai"', '"Inter"', 'system-ui', 'sans-serif'],
        mono: ['"JetBrains Mono"', 'monospace'],
      },
      colors: {
        navy: '#1E293B',
        brand: '#2563EB',
        'brand-dark': '#1D4ED8',
        hp: '#0096D6',
        canon: '#CC0000',
        epson: '#003399',
        brother: '#0067B1',
        zebra: '#F58220',
        ricoh: '#E60012',
        kyocera: '#C8102E',
      },
    },
  },
  plugins: [],
};
