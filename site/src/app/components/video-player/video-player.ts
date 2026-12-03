import { AfterViewInit, Component, CUSTOM_ELEMENTS_SCHEMA, ElementRef, EventEmitter, Input, Output, ViewChild } from '@angular/core';
import { safeLocalStorage } from '../../services/browser-globals';

// Плеер VidStack тянет за собой ~200 КБ JS. Импорты держим здесь, а не в
// main.ts: компонент подключается только при открытии видео (@defer), поэтому
// каталог и остальные страницы грузятся без библиотеки плеера.
import 'vidstack/player';
import 'vidstack/player/ui';
import 'vidstack/player/layouts/default';

/** Озвучка файла — та же форма, что отдаёт data в mediaInfo.episodes[].audio. */
interface AudioInfo {
  index: number;
  language?: string;
  title?: string;
  default?: boolean;
}

interface AudioChoice {
  id: number;
  label: string;
}

const LANG_LABEL: Record<string, string> = {
  ru: 'Русский', rus: 'Русский',
  ja: 'Японский', jpn: 'Японский',
  en: 'Английский', eng: 'Английский',
  uk: 'Украинский', ukr: 'Украинский',
};

/**
 * Обёртка VidStack-плеера.
 *
 * Стили плеера приходят из сборки приложения (angular.json подключает
 * node_modules/vidstack/player/styles/*.css в общий styles-*.css), поэтому
 * наружу за CSS ничего не ходит — всё отдаёт наш же сервер.
 *
 * Мультиозвучка: если файл собран в HLS с несколькими аудиогруппами, VidStack
 * (через hls.js) знает про дорожки, но своего меню не рисует — показываем своё
 * и переключаем hls.audioTrack. Для обычного mp4 дорожек одна, меню скрыто.
 */
@Component({
  selector: 'app-video-player',
  schemas: [CUSTOM_ELEMENTS_SCHEMA],
  // Хост — блочный на всю ширину: плеер считает размер от родителя
  // (width: min(100%, 960px)), и с inline-хостом получался 0×0.
  styles: [
    `
      :host { display: block; width: 100%; }
      .nnir-audio {
        display: flex; flex-wrap: wrap; align-items: center; gap: 0.4rem;
        padding: 0.55rem 0.15rem 0;
      }
      .nnir-audio-label {
        font-size: 11px; text-transform: uppercase; letter-spacing: 0.05em;
        color: rgba(255, 255, 255, 0.45); margin-right: 0.15rem;
      }
      .nnir-audio-btn {
        font-size: 12px; line-height: 1; padding: 0.45rem 0.8rem;
        border-radius: 999px; cursor: pointer;
        color: rgba(255, 255, 255, 0.78);
        background: rgba(255, 255, 255, 0.08);
        border: 1px solid rgba(255, 255, 255, 0.14);
        transition: background 0.15s, color 0.15s;
      }
      .nnir-audio-btn:hover { color: #fff; background: rgba(255, 255, 255, 0.16); }
      .nnir-audio-btn.is-active {
        color: #0b0b10; background: #f4f4f5; border-color: #f4f4f5; font-weight: 600;
      }
    `,
  ],
  template: `
    <media-player
      #player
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

    @if (audioTracks.length > 1) {
      <div class="nnir-audio" role="group" aria-label="Выбор озвучки">
        <span class="nnir-audio-label">Озвучка</span>
        @for (track of audioTracks; track track.id) {
          <button
            type="button"
            class="nnir-audio-btn"
            [class.is-active]="track.id === currentAudio"
            [attr.aria-pressed]="track.id === currentAudio"
            (click)="selectAudio(track.id)">{{ track.label }}</button>
        }
      </div>
    }
  `,
})
export class VideoPlayerComponent implements AfterViewInit {
  @ViewChild('player', { static: true }) private playerRef?: ElementRef<HTMLElement>;

  @Input({ required: true }) src = '';
  @Input() poster = '';
  /** URL WebVTT с главами (пусто — глав нет, таймлайн обычный). */
  @Input() set chaptersSrc(url: string) {
    this.chaptersTracks = url ? [url] : [];
  }
  protected chaptersTracks: string[] = [];

  /**
   * Озвучки из mediaInfo заказа. Сами по себе они меню не рисуют — только
   * подсказывают подписи, когда HLS отдал технические имена вроде «audio_1».
   */
  @Input() set audio(list: AudioInfo[] | null) {
    this.audioInfo = list ?? [];
    this.audioTracks = []; // новая серия — старые дорожки уже неактуальны
    if (this.audioInfo.length > 1) this.readAudio(0);
  }
  private audioInfo: AudioInfo[] = [];
  /** hls.js-инстанс; приходит событием «hls-instance» от VidStack. */
  private hlsInstance: HlsLike | null = null;

  protected audioTracks: AudioChoice[] = [];
  protected currentAudio = 0;

  /**
   * Сборка VidStack по умолчанию тянет hls.js с jsDelivr — сайт не должен
   * ходить в CDN. Отдаём провайдеру динамический импорт из своего бандла:
   * hls.js подгружается только когда реально открыли HLS-файл.
   */
  ngAfterViewInit(): void {
    const el = this.playerRef?.nativeElement as
      | (HTMLElement & { provider?: { type?: string; instance?: HlsLike } })
      | undefined;
    if (!el) return;
    el.addEventListener('provider-change', (event) => {
      const provider = (event as CustomEvent).detail as
        | { type?: string; library?: unknown }
        | null;
      if (provider && provider.type === 'hls') {
        // VidStack ждёт от library() модуль и берёт из него .default — если
        // вернуть сразу конструктор, импорт считается неудачным и плеер молча
        // уходит в нативное воспроизведение. Плюс подменяем конструктор
        // прокси: только так можно достать hls.js-инстанс (provider.instance
        // у VidStack пуст) и его список озвучек.
        provider.library = () =>
          import('hls.js').then((m) => {
            const Base = m.default as unknown as { new (config?: unknown): HlsLike };
            const owner = this;
            const Traced = new Proxy(Base, {
              construct(target, args) {
                const instance = Reflect.construct(target, args) as HlsLike;
                owner.hlsInstance = instance;
                // Отладочная ручка: из консоли видно, какая дорожка включена
                // (audioTrack) и какие есть (audioTracks). SSR её не трогает.
                if (typeof window !== 'undefined') {
                  (window as unknown as Record<string, unknown>)['__nnirHls'] = instance;
                }
                owner.readAudio(0);
                return instance;
              },
            });
            return { ...m, default: Traced } as unknown as typeof m;
          });
      }
      // Новая серия/поток — ждём манифест и заново собираем меню.
      this.audioTracks = [];
      if (provider?.type === 'hls') setTimeout(() => this.readAudio(0), 300);
    });
    el.addEventListener('can-play', () => this.readAudio(0));
  }

  /** hls.js-инстанс VidStack'а; null — файл играется прогрессивно. */
  private hls(): HlsLike | null {
    if (this.hlsInstance) return this.hlsInstance;
    const el = this.playerRef?.nativeElement as
      | (HTMLElement & { provider?: { type?: string; instance?: HlsLike } })
      | undefined;
    const provider = el?.provider;
    return provider?.type === 'hls' ? provider.instance ?? null : null;
  }

  /**
   * Дорожки появляются после разбора манифеста, поэтому несколько коротких
   * попыток: can-play может прийти раньше, чем hls.js отдаст audioTracks.
   */
  private readAudio(attempt: number): void {
    const hls = this.hls();
    const remote = hls?.audioTracks ?? [];
    if (!remote.length) {
      if (attempt < 12) {
        setTimeout(() => this.readAudio(attempt + 1), 250);
      }
      return;
    }
    this.audioTracks = remote.map((track, i) => ({
      id: typeof track.id === 'number' ? track.id : i,
      label: this.labelFor(track, i),
    }));
    const saved = Number(safeLocalStorage()?.getItem('nnir:audio'));
    const wanted = this.audioTracks.some((t) => t.id === saved)
      ? saved
      : remote.findIndex((t) => t.default) >= 0
        ? remote.findIndex((t) => t.default)
        : typeof hls?.audioTrack === 'number'
          ? hls.audioTrack
          : 0;
    this.applyAudio(wanted);
  }

  /** Подпись дорожки: из манифеста, иначе из mediaInfo, иначе по языку. */
  private labelFor(track: { name?: string; lang?: string }, i: number): string {
    const name = (track.name ?? '').replace(/_/g, ' ').trim();
    const generic = !name || /^audio[ _-]?\d+$/i.test(name);
    const info = this.audioInfo[i];
    if (generic && info) {
      const lang = (info.language ?? '').toLowerCase();
      return info.title || LANG_LABEL[lang] || `Дорожка ${i + 1}`;
    }
    return name || LANG_LABEL[(track.lang ?? '').toLowerCase()] || `Дорожка ${i + 1}`;
  }

  protected selectAudio(id: number): void {
    this.applyAudio(id);
    try {
      localStorage.setItem('nnir:audio', String(id));
    } catch {
      // приватный режим — просто не запоминаем выбор
    }
  }

  private applyAudio(id: number): void {
    const hls = this.hls();
    if (!hls || !Number.isFinite(id)) return;
    hls.audioTrack = id;
    this.currentAudio = id;
  }

  @Output() timeUpdate = new EventEmitter<Event>();
  @Output() pause = new EventEmitter<Event>();
  @Output() loadedMetadata = new EventEmitter<Event>();
  @Output() volumeChange = new EventEmitter<Event>();
  @Output() rateChange = new EventEmitter<Event>();
}

/** Минимум от hls.js, который нам нужен (полный тип тянет его в бандл). */
interface HlsLike {
  audioTracks?: { id?: number; name?: string; lang?: string; default?: boolean }[];
  audioTrack?: number;
}
