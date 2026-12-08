import type { Metadata } from 'next';
import './globals.css';
import './workspace.css';
import './digest.css';
import './forecast.css';

export const metadata: Metadata = {
  metadataBase: new URL(process.env.NEXT_PUBLIC_SITE_URL?.trim() || 'http://localhost:3000'),
  title: '观星 A股｜自选股与策略选股',
  description: '专注 A 股的自选股、多策略、大盘量能与板块概念龙头观察台。',
  openGraph: {
    title: '观星 A股｜自选股与多策略观察台',
    description: '在同一处查看 A 股自选、公开策略、三种 AI 每日选股观点、大盘量能与板块概念龙头。',
    type: 'website',
    locale: 'zh_CN',
    images: [{ url: '/og.png', width: 1200, height: 630, alt: '观星 A股，自选股与多策略观察台' }],
  },
  twitter: {
    card: 'summary_large_image',
    title: '观星 A股｜自选股与多策略观察台',
    description: '在同一处查看 A 股自选、公开策略、三种 AI 每日选股观点、大盘量能与板块概念龙头。',
    images: ['/og.png'],
  },
};

export default function RootLayout({ children }: Readonly<{ children: React.ReactNode }>) {
  return (
    <html lang="zh-CN">
      <body>{children}</body>
    </html>
  );
}
