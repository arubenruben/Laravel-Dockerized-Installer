<?php

namespace Tests\Feature;

use App\Models\User;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Support\Facades\Artisan;
use Illuminate\Support\Facades\File;
use Illuminate\Support\Facades\Route;
use Inertia\Testing\AssertableInertia as Assert;
use RuntimeException;
use Tests\TestCase;

class ErrorPagesTest extends TestCase
{
    use RefreshDatabase;

    protected function setUp(): void
    {
        parent::setUp();

        $this->withoutVite();
        config(['app.debug' => false]);
    }

    public function test_an_unknown_address_shows_the_not_found_page(): void
    {
        $this->get('/this-page-does-not-exist')
            ->assertNotFound()
            ->assertInertia(fn (Assert $page) => $page
                ->component('errors/Show')
                ->where('status', 404)
                ->where('auth.user', null));
    }

    public function test_the_page_knows_who_is_signed_in(): void
    {
        $user = User::factory()->create();
        Route::middleware('web')->get('/missing-record/{user}', fn (User $user) => $user->name);

        foreach (['/this-page-does-not-exist', '/missing-record/0'] as $address) {
            $this->actingAs($user)->get($address)
                ->assertNotFound()
                ->assertInertia(fn (Assert $page) => $page->where('auth.user.id', $user->id));
        }
    }

    public function test_a_forbidden_page_says_why(): void
    {
        Route::middleware('web')->get('/forbidden', fn () => abort(403, 'Only for editors.'));

        $this->get('/forbidden')
            ->assertForbidden()
            ->assertInertia(fn (Assert $page) => $page->where('status', 403)->where('message', 'Only for editors.'));
    }

    public function test_a_server_error_gives_no_details_away(): void
    {
        Route::middleware('web')->get('/broken', fn () => throw new RuntimeException('secret detail'));

        $this->get('/broken')
            ->assertInternalServerError()
            ->assertDontSee('secret detail')
            ->assertInertia(fn (Assert $page) => $page->component('errors/Show')->where('status', 500));
    }

    public function test_a_server_error_shows_the_stack_trace_in_debug_mode(): void
    {
        config(['app.debug' => true]);
        Route::middleware('web')->get('/broken', fn () => throw new RuntimeException('secret detail'));

        $this->get('/broken')->assertInternalServerError()->assertSee('secret detail');
    }

    public function test_laravels_own_page_is_the_way_out_when_this_one_fails_too(): void
    {
        Route::middleware('web')->get('/broken', function () {
            config(['inertia.testing.ensure_pages_exist' => false]);
            view()->composer('app', fn () => throw new RuntimeException('secret detail'));

            abort(500);
        });

        $this->get('/broken')->assertInternalServerError()->assertSee('Server Error')->assertDontSee('secret detail');
    }

    public function test_a_json_request_gets_json(): void
    {
        $this->getJson('/this-page-does-not-exist')->assertNotFound()->assertJsonStructure(['message']);
        $this->get('/api/this-page-does-not-exist')->assertNotFound()->assertJsonStructure(['message']);
    }

    public function test_the_maintenance_page_needs_nothing_but_itself(): void
    {
        $storage = sys_get_temp_dir().'/maintenance-'.uniqid();
        File::makeDirectory("{$storage}/framework", recursive: true);
        $this->app->useStoragePath($storage);

        try {
            Artisan::call('down', ['--render' => 'errors::503', '--retry' => 60]);
            $down = json_decode(File::get("{$storage}/framework/down"), true);
        } finally {
            File::deleteDirectory($storage);
        }

        $this->assertSame(60, (int) $down['retry']);
        $this->assertStringContainsString('<meta http-equiv="refresh" content="60">', $down['template']);
        $this->assertDoesNotMatchRegularExpression('#<(script|link|img)|/build/#', $down['template']);
    }
}
