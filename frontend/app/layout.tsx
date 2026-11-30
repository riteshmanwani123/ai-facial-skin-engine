import type { Metadata } from "next";

export const metadata: Metadata = {
  title: "CLARITY by Dr. Tanya | AI Facial Skin Engine",
  description: "AI Facial Skin Engine",
};

// NEXT_PUBLIC_DEMO_BUTTONS=0 (set it in Vercel and redeploy) removes the one-click demo sign-in buttons from /login.
const DEMO_BUTTONS = process.env.NEXT_PUBLIC_DEMO_BUTTONS !== "0";

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="en">
      <head>
        <script dangerouslySetInnerHTML={{ __html: `window.CLARITY_CONFIG=${JSON.stringify({ demoButtons: DEMO_BUTTONS })};` }} />
        {/* eslint-disable-next-line @next/next/no-sync-scripts */}
        <script src="/js/clarity-net.js?v=20261130" />
        <link
          rel="stylesheet"
          href="https://fonts.googleapis.com/css2?family=Inter:wght@300;400;500;600;700;800&family=Playfair+Display:wght@500;600;700&family=Lora:ital,wght@0,400;0,500;0,600;1,400&display=swap"
        />
        <link
          rel="stylesheet"
          href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.4.0/css/all.min.css"
        />
      </head>
      <body>{children}</body>
    </html>
  );
}
