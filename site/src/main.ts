import { bootstrapApplication } from '@angular/platform-browser';
import { appConfig } from './app/app.config';
import { App } from './app/app';
import 'vidstack/player';
import 'vidstack/player/ui';
import 'vidstack/player/layouts/default';

bootstrapApplication(App, appConfig)
  .catch((err) => console.error(err));
