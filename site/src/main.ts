import { bootstrapApplication } from '@angular/platform-browser';
import { appConfig } from './app/app.config';
import { App } from './app/app';

// VidStack подключается лениво — в компоненте плеера (components/video-player),
// чтобы библиотека не попадала в стартовый бандл каталога.

bootstrapApplication(App, appConfig)
  .catch((err) => console.error(err));
