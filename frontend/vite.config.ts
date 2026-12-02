import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import Components from 'unplugin-vue-components/vite'
import { ElementPlusResolver } from 'unplugin-vue-components/resolvers'

export default defineConfig({
  plugins: [
    vue(),
    Components({ resolvers: [ElementPlusResolver({ importStyle: 'css' })] }),
  ],
  server: {
    port: 5173,
    proxy: { '/api': 'http://127.0.0.1:9900' },
    watch: { usePolling: true, interval: 400 },
  },
})
