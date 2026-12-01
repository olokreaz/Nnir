import { Component, CUSTOM_ELEMENTS_SCHEMA, EventEmitter, Input, Output } from '@angular/core';

// Плеер VidStack тянет за собой ~200 КБ JS. Импорты держим здесь, а не в
// main.ts: компонент подключается только при открытии видео (@defer), поэтому
// каталог и остальные страницы грузятся без библиотеки плеера.
import 'vidstack/player';
import 'vidstack/player/ui';
import 'vidstack/player/layouts/default';

/**
 * Обёртка VidStack-плеера.
 *
 * Стили плеера приходят из сборки приложения (angular.json подключает
 * node_modules/vidstack/player/styles/*.css в общий styles-*.css), поэтому
 * наружу за CSS ничего не ходит — всё отдаёт наш же сервер.
 */
@Component({
  selector: 'app-video-player',
  schemas: [CUSTOM_ELEMENTS_SCHEMA],
  // Хост — блочный на всю ширину: плеер считает размер от родителя
  // (width: min(100%, 960px)), и с inline-хостом получался 0×0.
  styles: [':host { display: block; width: 100%; }'],
  template: `
    <media-player
      [attr.src]="src"
      media-type="video"
      class="nnir-player"
      [attr.poster]="poster"
      (time-update)="timeUpdate.emit($event)"
      (pause)="pause.emit($event)"
      (loaded-metadata)="loadedMetadata.emit($event)"
      (volume-change)="volumeChange.emit($event)"
      (rate-change)="rateChange.emit($event)">
      <media-provider>
        <!-- Главы треком (WebVTT), а не пропсами: VidStack по kind="chapters"
             сам режет таймлайн на секции (media-slider-chapters в layout по
             умолчанию) и подписывает их в превью при наведении — как YouTube.
             @for по URL, а не @if: смена серии должна пересоздать <track>,
             иначе плеер продолжит показывать главы прошлой серии. -->
        @for (trackSrc of chaptersTracks; track trackSrc) {
          <track kind="chapters" [attr.src]="trackSrc" srclang="ru" label="Главы" default />
        }
      </media-provider>
      <media-video-layout></media-video-layout>
    </media-player>
  `,
})
export class VideoPlayerComponent {
  @Input({ required: true }) src = '';
  @Input() poster = '';
  /** URL WebVTT с главами (пусто — глав нет, таймлайн обычный). */
  @Input() set chaptersSrc(url: string) {
    this.chaptersTracks = url ? [url] : [];
  }
  protected chaptersTracks: string[] = [];

  @Output() timeUpdate = new EventEmitter<Event>();
  @Output() pause = new EventEmitter<Event>();
  @Output() loadedMetadata = new EventEmitter<Event>();
  @Output() volumeChange = new EventEmitter<Event>();
  @Output() rateChange = new EventEmitter<Event>();
}
