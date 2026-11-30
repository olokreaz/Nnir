import { Component, ElementRef, Input, ViewChild } from '@angular/core';
import { RouterLink } from '@angular/router';
import { Title } from '../../models/title';
import { TitleCardComponent } from '../title-card/title-card';

/**
 * Горизонтальная лента тайтлов: заголовок, «Смотреть все →» и прокрутка
 * стрелками. На главной так выводятся «Рекомендуем», «Всякая всячина» и
 * жанровые ленты (до N карточек в строке, остальное — на странице жанра).
 */
@Component({
  selector: 'app-title-row',
  imports: [RouterLink, TitleCardComponent],
  template: `
    <section class="max-w-7xl mx-auto px-4 sm:px-6 py-7">
      <div class="flex items-end justify-between gap-3 mb-4">
        <div class="min-w-0">
          <h2 class="text-lg sm:text-xl font-bold truncate">{{ heading }}</h2>
          @if (hint) {
            <p class="text-xs sm:text-sm text-mute mt-0.5">{{ hint }}</p>
          }
        </div>
        <div class="flex items-center gap-3 shrink-0">
          @if (moreLink) {
            <a [routerLink]="moreLink" class="text-sm text-neon-rose hover:underline whitespace-nowrap">Смотреть все →</a>
          }
          @if (items.length > 4) {
            <div class="hidden sm:flex items-center gap-1">
              <button type="button" (click)="scroll(-1)" aria-label="Прокрутить влево"
                      class="w-8 h-8 rounded-full border border-border bg-surface text-mute hover:text-pastel hover:border-neon-rose/50 transition">‹</button>
              <button type="button" (click)="scroll(1)" aria-label="Прокрутить вправо"
                      class="w-8 h-8 rounded-full border border-border bg-surface text-mute hover:text-pastel hover:border-neon-rose/50 transition">›</button>
            </div>
          }
        </div>
      </div>

      <div #track class="flex gap-4 overflow-x-auto scroll-smooth pb-2 snap-x">
        @for (t of items; track t.id) {
          <div class="shrink-0 w-36 sm:w-40 md:w-44 snap-start">
            <app-title-card [t]="t" />
          </div>
        }
      </div>
    </section>
  `,
})
export class TitleRowComponent {
  @Input({ required: true }) heading!: string;
  @Input({ required: true }) items: Title[] = [];
  @Input() hint?: string;
  /** Куда ведёт «Смотреть все»: строка или массив для routerLink. */
  @Input() moreLink?: string | (string | number)[];

  @ViewChild('track') private track?: ElementRef<HTMLElement>;

  protected scroll(dir: -1 | 1): void {
    const el = this.track?.nativeElement;
    if (!el) return;
    el.scrollBy({ left: dir * Math.max(320, Math.round(el.clientWidth * 0.8)), behavior: 'smooth' });
  }
}
