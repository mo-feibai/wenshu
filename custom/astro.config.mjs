// @ts-check
import { defineConfig } from 'astro/config';

export default defineConfig({
  site: 'http://127.0.0.1:8903',
  markdown: {
    // 代码高亮用双主题：构建期只输出 --shiki-light / --shiki-dark 变量，
    // 实际颜色交给 theme.css 按 [data-theme] 取（单主题会把深色写死成内联色值，
    // 浅色主题下就成了「浅灰字 + 近白底」，几乎看不清）。
    shikiConfig: {
      themes: { light: 'github-light', dark: 'github-dark' },
      defaultColor: false,
      wrap: false,
    },
  },
});
