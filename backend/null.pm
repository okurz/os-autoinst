# Copyright SUSE LLC
# SPDX-License-Identifier: GPL-2.0-or-later

=head2 backend::null

Provides a dummy no-op backend implementation used primarily for unit testing
and dry runs without running an actual SUT. It implements the minimal
backend::baseclass interface with stubbed lifecycle and command methods.
Instantiated by backend::driver when the BACKEND setting is null. See
backend::qemu or backend::baseclass for concrete backend implementations.

=cut

package backend::null;
use Mojo::Base 'backend::baseclass', -signatures;

sub new ($self) { $self->SUPER::new }

sub do_start_vm ($self, @) { {} }

sub do_stop_vm ($self, @) { }

sub do_extract_assets ($self, @) { }

sub run_cmd ($self, @) { }

sub can_handle ($self, @) { }

sub is_shutdown ($self, @) { 1 }

sub stop_serial_grab ($self, @) { }

1;
