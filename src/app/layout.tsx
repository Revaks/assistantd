import type { Metadata } from "next";
import type { ReactNode } from "react";
import "./globals.css";

export const metadata: Metadata = {
  title: "assistantd — панель управления",
  description:
    "Локальный автономный ИИ-ассистент: напоминания, outbox с ретраями, аудит, doctor. Веб-стенд Этапа 1.",
};

export default function RootLayout({ children }: { children: ReactNode }) {
  return (
    <html lang="ru">
      <body className="antialiased">{children}</body>
    </html>
  );
}
