import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

// 新版前端挂在站点根路径（Flask 托管 web/dist）；dev 模式下 /api 代理到 Flask
export default defineConfig({
  base: '/',
  plugins: [react()],
  server: {
    port: 5173,
    proxy: {
      '/api': {
        target: 'http://127.0.0.1:5002',
        changeOrigin: true,
      },
    },
  },
  build: {
    outDir: 'dist',
    sourcemap: false,
    chunkSizeWarningLimit: 1200,
    rollupOptions: {
      output: {
        // 拆出体积大的第三方库：首屏不需要的 ECharts 随日内抽屉/子页面按需加载，函数形式避免把整包入口拉进来破坏 tree-shaking
        manualChunks(id) {
          const norm = id.replace(/\\/g, '/');
          if (!norm.includes('/node_modules/')) return undefined;
          if (
            norm.includes('/node_modules/echarts/') ||
            norm.includes('/node_modules/zrender/') ||
            norm.includes('/node_modules/echarts-for-react/') ||
            norm.includes('/node_modules/size-sensor/')
          ) {
            return 'echarts';
          }
          if (
            norm.includes('/node_modules/react/') ||
            norm.includes('/node_modules/react-dom/') ||
            norm.includes('/node_modules/scheduler/') ||
            norm.includes('/node_modules/react-router/') ||
            norm.includes('/node_modules/react-router-dom/') ||
            norm.includes('/node_modules/@remix-run/router/') ||
            norm.includes('/node_modules/@tanstack/react-query/') ||
            norm.includes('/node_modules/@tanstack/query-core/')
          ) {
            return 'react';
          }
          if (
            norm.includes('/node_modules/antd/') ||
            norm.includes('/node_modules/@ant-design/') ||
            norm.includes('/node_modules/@rc-component/') ||
            /\/node_modules\/rc-[^/]+\//.test(norm) ||
            norm.includes('/node_modules/dayjs/')
          ) {
            return 'antd';
          }
          return undefined;
        },
      },
    },
  },
});
