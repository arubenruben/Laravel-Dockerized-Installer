<?php

namespace App\Exceptions;

use Illuminate\Http\JsonResponse;
use Inertia\ExceptionResponse;
use Symfony\Component\HttpFoundation\Response;
use Throwable;

/**
 * Shows a 403, 404 or 500 as a page of the app, resources/js/pages/errors/Show.
 */
class ErrorPage
{
    /**
     * Null keeps the response that Laravel made.
     */
    public function __invoke(ExceptionResponse $error): ?Response
    {
        $status = $error->statusCode();

        $texts = match ($status) {
            403 => [__('Forbidden'), $error->exception->getMessage() ?: __('You are not allowed to open this page.')],
            404 => [__('Not Found'), __('This page does not exist, or it has moved.')],
            500 => [__('Server Error'), __('Something went wrong on our side. Please try again later.')],
            default => null,
        };

        if ($texts === null || $error->response instanceof JsonResponse) {
            return null;
        }

        // In development the stack trace is more useful.
        if ($status === 500 && config()->boolean('app.debug')) {
            return null;
        }

        try {
            return $error
                ->render('errors/Show', [
                    'status' => $status,
                    'title' => $texts[0],
                    'message' => $texts[1],
                    'homeLabel' => __('Back to the home page'),
                ])
                ->withSharedData()
                ->toResponse($error->request);
        } catch (Throwable $exception) {
            // What broke the request, such as the database, can break this page too.
            report($exception);

            return null;
        }
    }
}
