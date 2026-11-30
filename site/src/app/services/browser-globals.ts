/**
 * Безопасный доступ к браузерным глобальным объектам.
 *
 * Приложение рендерится и на сервере (SSR), где нет ни `localStorage`, ни
 * `window`: обращение к ним на сервере роняет рендер страницы. Все места,
 * которые трогают хранилище или события окна, ходят через эти помощники.
 */

/** Мы в Node (SSR), а не в браузере. В Node 22+ есть «экспериментальный»
 *  localStorage, который падает/шумит без --localstorage-file, поэтому
 *  под Node считаем хранилище отсутствующим. */
const isNodeRuntime: boolean =
  typeof process !== 'undefined' && !!process.versions?.node;

/** localStorage, если он есть (браузер), иначе null (сервер). */
export function safeLocalStorage(): Storage | null {
  if (isNodeRuntime) return null;
  try {
    return typeof localStorage === 'undefined' ? null : localStorage;
  } catch {
    // Приватный режим/запрет cookies — тоже считаем, что хранилища нет.
    return null;
  }
}

/** Мы в браузере (есть window/document), а не в SSR-рендере. */
export const isBrowserRuntime: boolean =
  typeof window !== 'undefined' && typeof document !== 'undefined';
