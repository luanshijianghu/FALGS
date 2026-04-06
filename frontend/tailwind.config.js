/** @type {import('tailwindcss').Config} */
export default {
  content: ['./index.html', './src/**/*.{ts,tsx}'],
  theme: {
    extend: {
      typography: {
        DEFAULT: {
          css: {
            color: '#d1d5db',
            a: { color: '#60a5fa' },
            code: { color: '#f9a8d4', backgroundColor: '#1f2937', padding: '2px 4px', borderRadius: '4px' },
            'code::before': { content: '""' },
            'code::after': { content: '""' },
            pre: { backgroundColor: '#111827' },
          },
        },
      },
    },
  },
  plugins: [],
}
