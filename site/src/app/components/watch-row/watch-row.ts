import { Component, Input } from '@angular/core';
import { RouterLink } from '@angular/router';

/** Карточка «прямо в плеер»: скачанный тайтл или продолжение с места. */
export interface WatchCard {
  orderId: string;
  titleId: string;
  title: string;
  poster: string;
  /** Подпись под названием: «E05 · 12:34» или «4 серии». */
  label: string;
  /** Процент просмотра 0–100 (0 — ещё не начинали). */
  pct: number;
  /** Серия для ссылки на плеер. */
  episode: number;
}

/**
 * Лента «прямо в плеер»: карточки ведут не на страницу тайтла, а сразу в
 * /watch/{заказ}?episode=N — это скачанные и уже готовые вещи с главной.
 */
@Component({
  selector: 'app-watch-row',
  imports: [RouterLink],
  template: `
    <section class="max-w-7xl mx-auto px-4 sm:px-6 py-7">
      <div class="flex items-end justify-between gap-3 mb-4">
        <div class="min-w-0">
          <h2 class="text-lg sm:text-xl font-bold truncate">{{ heading }}</h2>
          @if (hint) {
            <p class="text-xs sm:text-sm text-mute mt-0.5">{{ hint }}</p>
          }
        </div>
        @if (moreLink) {
          <a [routerLink]="moreLink" class="text-sm text-neon-rose hover:underline whitespace-nowrap shrink-0">Все →</a>
        }
      </div>

      <div class="flex gap-4 overflow-x-auto pb-2">
        @for (c of items; track c.orderId + ':' + c.episode) {
          <a [routerLink]="['/watch', c.orderId]" [queryParams]="{ episode: c.episode }"
             class="shrink-0 w-36 sm:w-40 md:w-44 group">
            <div class="relative rounded-xl overflow-hidden border border-border bg-surface2 aspect-[2/3]">
              @if (c.poster) {
                <img [src]="c.poster" [alt]="c.title" loading="lazy"
                     class="w-full h-full object-cover transition duration-300 group-hover:scale-105" />
              } @else {
                <div class="w-full h-full flex items-center justify-center text-3xl bg-gradient-to-br from-surface2 to-surface">🎬</div>
              }
              <span class="absolute inset-0 flex items-center justify-center opacity-0 group-hover:opacity-100 bg-black/35 transition">
                <span class="w-10 h-10 rounded-full bg-neon-rose text-white flex items-center justify-center text-lg">▶</span>
              </span>
              @if (c.pct > 0) {
                <span class="absolute left-0 right-0 bottom-0 h-1 bg-black/60">
                  <span class="block h-full bg-neon-rose" [style.width.%]="c.pct"></span>
                </span>
              }
            </div>
            <div class="mt-2 text-sm font-semibold truncate" [title]="c.title">{{ c.title }}</div>
            <div class="text-[11px] text-mute truncate">{{ c.label }}</div>
          </a>
        }
      </div>
    </section>
  `,
})
export class WatchRowComponent {
  @Input({ required: true }) heading = '';
  @Input() hint = '';
  @Input() items: WatchCard[] = [];
  @Input() moreLink: string | (string | number)[] | null = null;
}
