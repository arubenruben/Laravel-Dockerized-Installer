{{--
    Shown in maintenance mode. `php artisan down --render="errors::503"` stores this page's HTML,
    and public/index.php sends it without starting Laravel. So everything is in this file: a deploy
    may be replacing the CSS and JavaScript in public/build at that moment.
--}}
@php($retryAfter ??= isset($exception) ? ($exception->getHeaders()['Retry-After'] ?? null) : null)
<!DOCTYPE html>
<html lang="{{ str_replace('_', '-', app()->getLocale()) }}">
    <head>
        <meta charset="utf-8">
        <meta name="viewport" content="width=device-width, initial-scale=1">
        @if ($retryAfter)
            <meta http-equiv="refresh" content="{{ (int) $retryAfter }}">
        @endif
        <title>{{ __('Service Unavailable') }} - {{ config('app.name') }}</title>
        <style>
            :root { color-scheme: light dark; }
            body {
                margin: 0;
                min-height: 100vh;
                display: grid;
                place-content: center;
                padding: 1.5rem;
                box-sizing: border-box;
                text-align: center;
                font-family: ui-sans-serif, system-ui, sans-serif;
                background: light-dark(#fff, #0a0a0a);
                color: light-dark(#0a0a0a, #fafafa);
            }
            h1 { margin: 0 0 .5rem; font-size: 1.5rem; font-weight: 600; }
            p { margin: 0; color: light-dark(#737373, #a3a3a3); }
        </style>
    </head>
    <body>
        <h1>{{ __('Service Unavailable') }}</h1>
        <p>{{ __(':name is being updated. Please try again in a moment.', ['name' => config('app.name')]) }}</p>
    </body>
</html>
