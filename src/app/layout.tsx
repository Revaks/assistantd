import "@fontsource-variable/manrope";
import "./globals.css";
export const metadata = {
  title: "assistantd — Напоминания",
  description: "Локальный помощник для напоминаний и таймеров",
};
export default function Layout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="ru">
      <body>{children}</body>
    </html>
  );
}
