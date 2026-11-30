/**
 * Хранилище данных клиента. Сейчас — localStorage (заглушка под ПР3).
 * Интерфейс асинхронный (Promise) специально: когда появится бэкенд, реализация
 * заменится на fetch/HTTP, а компоненты не изменятся ни на строку.
 */
export interface ClientStorage<T> {
  get(key: string): Promise<T | null>;
  set(key: string, value: T): Promise<void>;
  remove(key: string): Promise<void>;
}

import { safeLocalStorage } from './browser-globals';

/** localStorage-реализация с эмуляцией сетевой задержки (видно скелетоны).
 *  На сервере (SSR) хранилища нет — методы тихо ничего не делают. */
export class LocalStorageBackend<T> implements ClientStorage<T> {
  constructor(private readonly prefix: string, private readonly delayMs = 250) {}

  private fullKey(key: string): string {
    return `${this.prefix}:${key}`;
  }

  private wait(): Promise<void> {
    return new Promise((resolve) => setTimeout(resolve, this.delayMs));
  }

  async get(key: string): Promise<T | null> {
    await this.wait();
    const raw = safeLocalStorage()?.getItem(this.fullKey(key)) ?? null;
    if (!raw) return null;
    try {
      return JSON.parse(raw) as T;
    } catch {
      return null;
    }
  }

  async set(key: string, value: T): Promise<void> {
    await this.wait();
    safeLocalStorage()?.setItem(this.fullKey(key), JSON.stringify(value));
  }

  async remove(key: string): Promise<void> {
    await this.wait();
    safeLocalStorage()?.removeItem(this.fullKey(key));
  }
}
