import { Component, Input, OnChanges, signal } from '@angular/core';
import { RouterLink } from '@angular/router';
import { Title } from '../../models/title';

/**
 * Бегущая лента (marquee) для верхней строки «Избранное».
 * Список повторяется и дублируется целиком: сдвиг на -50% ширины даёт
 * бесшовный цикл. Наведение/фокус ставит анимацию на паузу, при
 * prefers-reduced-motion лента стоит на месте.
 */
@Component({
  selector: 'app-marquee-row',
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
          <a [routerLink]="moreLink" class="text-sm text-neon-rose hover:underline whitespace-nowrap shrink-0">Смотреть все →</a>
        }
      </div>

      <div class="nnir-marquee -mx-4 sm:mx-0">
        <div class="nnir-marquee-track" [style.--marquee-duration]="duration">
          @for (t of loop; track $index) {
            <a [routerLink]="['/title', t.id]" class="block shrink-0 w-32 sm:w-36 md:w-40 pr-4" tabindex="-1">
              <div class="relative rounded-xl overflow-hidden aspect-[2/3]">
                @if (t.poster && !failed().has(t.id)) {
                  <img [src]="t.poster" [alt]="t.title" loading="lazy" (error)="markFailed(t.id)"
                       class="absolute inset-0 w-full h-full object-cover" />
                } @else {
                  <div class="absolute inset-0 bg-gradient-to-br from-surface2 to-bg flex items-center justify-center">
                    <span class="text-4xl font-black text-mute/60">{{ t.title.charAt(0) }}</span>
                  </div>
                }
                <div class="absolute inset-0 bg-gradient-to-t from-black/85 via-black/20 to-transparent"></div>
                <span class="absolute top-2 left-2 px-2 py-0.5 rounded-md text-[10px] font-bold bg-black/70 text-neon-rose">
                  {{ t.rating.toLocaleString('ru-RU') }}
                </span>
                <div class="absolute inset-x-0 bottom-0 p-2">
                  <div class="text-xs font-semibold leading-snug">{{ t.title }}</div>
                  <div class="text-[10px] text-mute">{{ t.year }} · {{ t.genre }}</div>
                </div>
              </div>
            </a>
          }
        </div>
      </div>
    </section>
  `,
})
export class MarqueeRowComponent implements OnChanges {
  @Input({ required: true }) heading!: string;
  @Input({ required: true }) items: Title[] = [];
  @Input() hint?: string;
  @Input() moreLink?: string | (string | number)[];

  /** Продублированный список: первый экземпляр + его копия для бесшовности. */
  protected loop: Title[] = [];
  protected duration = '60s';
  /** id тайтлов, чей постер не загрузился — для них рисуем заглушку. */
  protected readonly failed = signal<Set<string>>(new Set());

  protected markFailed(id: string): void {
    const next = new Set(this.failed());
    next.add(id);
    this.failed.set(next);
  }

  ngOnChanges(): void {
    const base = this.items ?? [];
    if (base.length === 0) {
      this.loop = [];
      return;
    }
    // Набиваем ленту до 12 карточек, чтобы на широком экране не было пустоты.
    const filled: Title[] = [];
    while (filled.length < Math.max(base.length, 12)) {
      filled.push(...base);
    }
    this.loop = [...filled, ...filled];
    // Скорость ровная при любом количестве: ~6 секунд на карточку.
    this.duration = `${Math.max(30, filled.length * 6)}s`;
  }
}
