# Copyright SUSE LLC
# SPDX-License-Identifier: GPL-2.0-or-later

=head2 backend::virt

Base class for virtualized backends, providing default configuration for
virtual machine resources such as memory and CPU allocation. It implements
the backend::baseclass interface shared by all os-autoinst backends.
Subclassed by concrete virtualization drivers such as backend::qemu and
instantiated through backend::driver. See sibling backend::generalhw for the
corresponding hardware backend base.

=cut

package backend::virt;

use Mojo::Base 'backend::baseclass', -signatures;
use bmwqemu;

sub new ($class) {
    my $self = $class->SUPER::new;
    $bmwqemu::vars{QEMURAM} //= 1024;
    $bmwqemu::vars{QEMUCPUS} //= 1;
    return $self;
}

1;
