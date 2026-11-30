import {
  AngularNodeAppEngine,
  createNodeRequestHandler,
  isMainModule,
  writeResponseToNodeResponse,
} from '@angular/ssr/node';
import express from 'express';
import { request as httpRequest, type IncomingHttpHeaders } from 'node:http';
import { request as httpsRequest } from 'node:https';
import { join } from 'node:path';

const browserDistFolder = join(import.meta.dirname, '../browser');

/** Куда проксировать /api и /posters: имя сервиса берём из окружения. */
const apiBase = new URL(process.env['NNIR_API_BASE'] || 'http://127.0.0.1:8000');

const app = express();
const angularApp = new AngularNodeAppEngine();

/**
 * Прокси на FastAPI. Нужен, потому что браузерные запросы идут на тот же origin
 * (`/api/...`), а бэкенд живёт отдельным контейнером (в docker — http://api:8000).
 * Стримим тело без разбора: загрузка файлов и SSE работают как есть.
 */
function proxyToApi(req: express.Request, res: express.Response): void {
  const client = apiBase.protocol === 'https:' ? httpsRequest : httpRequest;
  const upstream = client(
    {
      protocol: apiBase.protocol,
      hostname: apiBase.hostname,
      port: apiBase.port || (apiBase.protocol === 'https:' ? 443 : 80),
      path: req.originalUrl,
      method: req.method,
      headers: { ...(req.headers as IncomingHttpHeaders), host: apiBase.host },
    },
    (up) => {
      res.writeHead(up.statusCode ?? 502, up.headers);
      up.pipe(res);
    },
  );
  upstream.on('error', () => {
    if (!res.headersSent) {
      res.writeHead(502, { 'content-type': 'application/json; charset=utf-8' });
    }
    res.end(JSON.stringify({ detail: 'Бэкенд недоступен' }));
  });
  req.pipe(upstream);
}

app.use('/api', proxyToApi);
app.use('/posters', proxyToApi);

/**
 * Example Express Rest API endpoints can be defined here.
 * Uncomment and define endpoints as necessary.
 *
 * Example:
 * ```ts
 * app.get('/api/{*splat}', (req, res) => {
 *   // Handle API request
 * });
 * ```
 */

/**
 * Serve static files from /browser
 */
app.use(
  express.static(browserDistFolder, {
    maxAge: '1y',
    index: false,
    redirect: false,
  }),
);

/**
 * Картинки и шрифты: если файла нет — честный 404, а не отрендеренная страница.
 * Иначе браузер получает HTML вместо постера и рисует битую картинку,
 * а в консоли видно 200 — непонятно, что сломалось.
 */
app.use('/img', (_req, res) => res.status(404).type('text/plain').send('Not found'));
app.use('/fonts', (_req, res) => res.status(404).type('text/plain').send('Not found'));

/**
 * Handle all other requests by rendering the Angular application.
 */
app.use((req, res, next) => {
  angularApp
    .handle(req)
    .then((response) => (response ? writeResponseToNodeResponse(response, res) : next()))
    .catch(next);
});

/**
 * Start the server if this module is the main entry point, or it is ran via PM2.
 * The server listens on the port defined by the `PORT` environment variable, or defaults to 4000.
 */
if (isMainModule(import.meta.url) || process.env['pm_id']) {
  const port = process.env['PORT'] || 4000;
  app.listen(port, (error) => {
    if (error) {
      throw error;
    }

    console.log(`Node Express server listening on http://localhost:${port}`);
  });
}

/**
 * Request handler used by the Angular CLI (for dev-server and during build) or Firebase Cloud Functions.
 */
export const reqHandler = createNodeRequestHandler(app);
