import { defineConfig, loadEnv } from 'vite'
import react from '@vitejs/plugin-react'
import tailwindcss from '@tailwindcss/vite'

// https://vitejs.dev/config/
export default defineConfig(({ command, mode }) => {
  // Vite вшивает VITE_* в бандл при сборке. Без них приложение собирается «успешно»
  // и падает уже у пользователя (supabaseUrl is required). Лучше упасть здесь:
  // Vercel тогда оставит предыдущий деплой, а в логе будет понятная причина.
  if (command === 'build') {
    const env = loadEnv(mode, process.cwd(), 'VITE_');
    const missing = ['VITE_SUPABASE_URL', 'VITE_SUPABASE_ANON_KEY'].filter((k) => !env[k]?.trim());
    if (missing.length) {
      throw new Error(
        `Не заданы переменные окружения для сборки (mode=${mode}): ${missing.join(', ')}. ` +
        'На Vercel: Settings → Environment Variables, включить нужное окружение (Preview/Production), ' +
        'затем Redeploy без build cache.',
      );
    }
  }
  return config;
})

const config = ({
  plugins: [
    react(),
    tailwindcss(),
  ],
  // The WebP encoder finds its .wasm next to itself (new URL(..., import.meta.url));
  // pre-bundling moves the JS and leaves the wasm behind, so keep it out.
  optimizeDeps: { exclude: ['@jsquash/webp'] },
  server: {
    host: '0.0.0.0', // Разрешить подключения со всех IP (телефона)
    port: 5173,      // Основной порт
  },
})
