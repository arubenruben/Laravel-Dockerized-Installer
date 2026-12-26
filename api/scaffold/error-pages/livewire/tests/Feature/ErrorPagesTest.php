<?php

namespace Tests\Feature;

use App\Models\User;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Illuminate\Support\Facades\Artisan;
use Illuminate\Support\Facades\File;
use Illuminate\Support\Facades\Route;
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
            ->assertSee(__('This page does not exist, or it has moved.'))
            ->assertDontSee(route('logout'));
    }

    public function test_a_signed_in_user_keeps_the_apps_layout(): void
    {
        $this->actingAs(User::factory()->create())
            ->get('/this-page-does-not-exist')
            ->assertNotFound()
            ->assertSee(route('logout'));
    }

    public function test_a_forbidden_page_says_why(): void
    {
        Route::middleware('web')->get('/forbidden', fn () => abort(403, 'Only for editors.'));

        $this->get('/forbidden')->assertForbidden()->assertSee('Only for editors.');
    }

    public function test_a_server_error_gives_no_details_away(): void
    {
        Route::middleware('web')->get('/broken', fn () => throw new RuntimeException('secret detail'));

        $this->get('/broken')
            ->assertInternalServerError()
            ->assertDontSee('secret detail')
            ->assertSee(__('Something went wrong on our side. Please try again later.'));
    }

    public function test_a_server_error_shows_the_stack_trace_in_debug_mode(): void
    {
        config(['app.debug' => true]);
        Route::middleware('web')->get('/broken', fn () => throw new RuntimeException('secret detail'));

        $this->get('/broken')->assertInternalServerError()->assertSee('secret detail');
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
