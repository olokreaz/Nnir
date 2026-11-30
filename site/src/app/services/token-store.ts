import { Injectable } from '@angular/core';
import { safeLocalStorage } from './browser-globals';

/**
 * Хранение токена. Вынесено отдельно от AuthService, чтобы Http-перехватчик
 * мог читать токен без циклической зависимости (AuthService ↔ HttpInterceptor).
 * Токен персистится в localStorage, чтобы переживать перезагрузку страницы.
 *
 * SSR: на сервере localStorage нет, поэтому работаем с полем в памяти —
 * серверный рендер всегда анонимный, токен живёт только в браузере.
 */
@Injectable({ providedIn: 'root' })
export class TokenStore {
  private readonly KEY = 'nnir:token';

  private token: string | null = null;

  constructor() {
    this.token = safeLocalStorage()?.getItem(this.KEY) ?? null;
  }

  get(): string | null {
    const raw = safeLocalStorage()?.getItem(this.KEY) ?? null;
    if (raw === null) return this.token;
    try {
      return JSON.parse(raw) as string;
    } catch {
      return raw; // legacy: токен лежал без JSON-обёртки
    }
  }

  set(token: string | null): void {
    this.token = token;
    const storage = safeLocalStorage();
    if (!storage) return;
    if (token) storage.setItem(this.KEY, JSON.stringify(token));
    else storage.removeItem(this.KEY);
  }
}
